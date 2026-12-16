"""Music follows the main program's rules: Sleeping -> Blacklisted, the Not Wanted lists, the main log and Settings."""
import logging
import time
from types import SimpleNamespace

import pytest

import database  # noqa: F401  (app import order)
from music import retry, store, worker


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, '_useless', {})
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    return tmp_path


@pytest.fixture
def conf(monkeypatch):
    """Queue / Debug settings as the queues read them."""
    from queues import sleeping_queue
    values = {('Queue', 'wake_limit'): '3', ('Queue', 'sleep_duration_minutes'): 30, ('Queue', 'blacklist_duration'): '30',
              ('Debug', 'disable_unblacklisting'): True}

    def get(section, key=None, default=None):
        return values.get((section, key), default)
    monkeypatch.setattr(retry, 'get_setting', get)
    monkeypatch.setattr(sleeping_queue, 'get_setting', lambda s, k=None, default=None: get(s, k, default))
    return values


def test_sleeps_up_to_the_wake_limit_then_blacklisted_for_good(conf):
    first = retry.after_failure(0)
    assert first['blacklisted'] == 0 and 29 * 60 < first['next_try'] - time.time() <= 30 * 60
    assert retry.after_failure(2)['blacklisted'] == 0
    last = retry.after_failure(3)
    assert last['blacklisted'] and last['next_try'] == 0  # unblacklisting is off (the default): never again
    assert 'Blacklisted' in retry.describe(last) and 'wake 1 of 3' in retry.describe(first)


def test_sleep_grows_like_the_queues_and_never_sleep_blacklists_at_once(conf):
    assert retry.after_failure(4)['blacklisted']  # past the limit of 3
    conf[('Queue', 'wake_limit')] = '24'
    assert retry.after_failure(8)['next_try'] - time.time() > 100 * 60  # 30 min doubled twice after 8 wakes
    conf[('Queue', 'wake_limit')] = '-1'
    assert retry.after_failure(0)['blacklisted']


def test_unblacklisting_brings_it_back_after_the_blacklist_duration(conf):
    conf[('Debug', 'disable_unblacklisting')] = False
    out = retry.after_failure(3)
    assert out['blacklisted'] and 29 * 86400 < out['next_try'] - time.time() <= 30 * 86400


def test_not_searched_at_all_uses_no_wake(conf):
    out = retry.after_failure(3, counts=False)  # music off, the mount down
    assert not out['blacklisted'] and out['next_try'] and out['wakes'] == 3


def test_failed_album_sleeps_and_wakes_until_blacklisted(db, conf, monkeypatch):
    started = []
    monkeypatch.setattr(worker, 'start', started.append)
    store.add('m1', artist='A', title='B')
    retry.fail_album('m1', 'No matching release found.')
    a = store.get('m1')
    assert a['state'] == store.FAILED and a['next_try'] and 'Sleeping' in a['error']
    retry.wake_due()
    assert started == []  # not due yet
    for wake in (1, 2, 3):
        store.update('m1', next_try=time.time() - 1)
        retry.wake_due()
        a = store.get('m1')
        assert started[-1] == 'm1' and a['state'] == store.WANTED and a['wakes'] == wake
        retry.fail_album('m1', 'No matching release found.')
    a = store.get('m1')
    assert a['blacklisted'] and a['next_try'] == 0 and a['error'].endswith('Blacklisted.')
    retry.wake_due()
    assert len(started) == 3 and not retry.wake_album('m1')  # a search request from SeerrNG waits too


def test_import_albums_leave_the_retries_to_their_songs(db, conf):
    store.add('x-1', artist='A', title='B', only=['Song'])
    retry.fail_album('x-1', 'No matching release found.')
    assert store.get('x-1')['next_try'] == 0


def test_failed_songs_sleep_and_wake_into_their_import(db, conf, monkeypatch):
    from music import importer
    started = []
    monkeypatch.setattr(importer, 'start', started.append)
    song = {'artist': 'A', 'album': 'B', 'album_artist': '', 'isrc': ''}
    iid = store.add_import('Liked', [{**song, 'title': 'S'}, {**song, 'title': 'T'}])
    store.set_import(iid, state='done')
    retry.fail_songs(iid, [0, 1])
    assert store.get_import(iid)['sleeping'] == 2
    store.set_song_retry(iid, [0], 0, time.time() - 1, 0)
    retry.wake_due()
    assert started == [iid] and store.get_import(iid)['state'] == 'fetching'
    assert [s['pos'] for s in store.import_songs(iid, 'matched')] == [0]
    assert store.song_retries(iid, [0]) == {0: (1, 0)}
    store.set_import(iid, state='paused')  # paused by hand: Continue decides
    store.set_song_retry(iid, [1], 0, time.time() - 1, 0)
    retry.wake_due()
    assert started == [iid] and store.import_songs(iid, 'failed')[0]['pos'] == 1


def test_releases_on_the_not_wanted_lists_are_left_out(monkeypatch):
    from database import not_wanted_magnets as nw
    h = 'a' * 40
    monkeypatch.setattr(nw, 'get_setting', lambda *a, **k: False)
    known = {h, 'ed914f26add1db0a7cc6a19c6358e5b0'}
    monkeypatch.setattr(nw, '_cached_set', lambda path, normalize=None, create_if_missing=False: (known, known))
    assert worker.not_wanted({'magnet': f'magnet:?xt=urn:btih:{h.upper()}&dn=x', 'key': 'k'})
    assert not worker.not_wanted({'magnet': 'magnet:?xt=urn:btih:' + 'b' * 40, 'key': 'k'})
    assert not worker.not_wanted({'magnet': '', 'link': 'http://j/dl', 'key': 'k'})  # no hash yet: tried, then known
    assert worker.not_wanted({'url': 'https://api.nzbgeek.info/api?t=get&id=ed914f26add1db0a7cc6a19c6358e5b0'})
    assert not worker.not_wanted({'url': 'https://api.nzbgeek.info/api?t=get&id=ff914f26add1db0a7cc6a19c6358e5b0'})


def test_a_release_the_mount_fails_for_good_goes_on_the_not_wanted_list(db, monkeypatch):
    from database import not_wanted_magnets as nw
    from music import mounts
    added = []
    monkeypatch.setattr(nw, 'add_to_not_wanted', added.append)
    monkeypatch.setattr(nw, 'add_to_not_wanted_nzb_guid', added.append)
    mount = type('M', (), {'why': {}, 'files': lambda self, job, name: (mounts.DEAD, [])})()
    store.add('m1', artist='A', title='B')
    album = store.get('m1')
    r = {'magnet': 'magnet:?xt=urn:btih:' + 'C' * 40, 'key': 'k1', 'name': 'A-B-FLAC'}
    assert not worker._finish(mount, album, 'job', {'tracks': [], 'min_tracks': 1}, {}, r['key'], r)
    u = {'url': 'https://nzb/getnzb/ed914f26add1db0a7cc6a19c6358e5b0.nzb', 'key': 'k2', 'name': 'A-B-FLAC'}
    assert not worker._finish(mount, album, 'job', {'tracks': [], 'min_tracks': 1}, {}, u['key'], u)
    assert added == ['c' * 40, u['url']] and store.dead(['k1', 'k2']) == {'k1', 'k2'}


def test_music_lines_are_tagged_in_the_main_log():
    from utilities.log_context import install_log_record_factory
    install_log_record_factory()
    rec = logging.getLogger('music.worker').makeRecord('music.worker', logging.INFO, __file__, 1, 'x', (), None)
    other = logging.getLogger('queues.x').makeRecord('queues.x', logging.INFO, __file__, 1, 'x', (), None)
    assert rec.item_tag == '[Music] ' and other.item_tag == ''


def test_saving_settings_checks_a_new_folder_and_links_the_library(tmp_path, monkeypatch):
    from music import config, jellyfin
    linked = []
    monkeypatch.setattr(worker, 'link_library', lambda key, path: linked.append((key, path)) or '12')
    monkeypatch.setattr(jellyfin, 'link_library', lambda key, path: linked.append(('jf', key)) or 'j1')
    new = {'library_path': str(tmp_path / 'nope') + '/', 'plex_library': 'new', 'quality': 'bad'}
    assert 'full path' in config.prepare(new, {})
    new = {'library_path': f' {tmp_path}/ ', 'plex_library': 'new', 'jellyfin_library': '', 'quality': 'bad', 'source': 'x'}
    assert config.prepare(new, {}) == ''
    assert new == {'library_path': str(tmp_path), 'plex_library': '12', 'jellyfin_library': '', 'quality': 'flac', 'source': 'usenet'}
    assert linked == [('new', str(tmp_path))]
    # Nothing changed: an old folder that is gone now does not block saving other settings, and nothing is linked again.
    old = {'library_path': '/gone', 'plex_library': '12'}
    assert config.prepare({'library_path': '/gone', 'plex_library': '12', 'enabled': False}, old) == ''
    assert len(linked) == 1
    monkeypatch.setattr(worker, 'link_library', lambda key, path: (_ for _ in ()).throw(ValueError('That Plex library does not exist any more.')))
    assert config.prepare({'library_path': str(tmp_path), 'plex_library': '99'}, {}) == 'Music: That Plex library does not exist any more.'


def test_settings_lists_answer_while_music_is_off(monkeypatch):
    from types import SimpleNamespace
    from werkzeug.exceptions import NotFound
    from routes import music_routes
    monkeypatch.setattr(worker, 'enabled', lambda: False)
    for endpoint in ('music.plex_libraries', 'music.jellyfin_libraries', 'music.lidarr_key'):
        monkeypatch.setattr(music_routes, 'request', SimpleNamespace(endpoint=endpoint))
        assert music_routes._only_when_enabled() is None
    monkeypatch.setattr(music_routes, 'request', SimpleNamespace(endpoint='music.index'))
    with pytest.raises(NotFound):
        music_routes._only_when_enabled()


def test_a_song_asked_for_again_starts_over(db, conf):
    iid = store.add_request({'artist': 'A', 'title': 'S'})
    retry.fail_songs(iid, [0])
    store.set_song_retry(iid, [0], 3, 0, time.time())  # blacklisted
    assert store.add_request({'artist': 'a', 'title': 's'}) == iid
    assert store.song_retries(iid, [0]) == {0: (0, 0)} and store.import_songs(iid, 'matched')


def test_threads_opening_a_new_music_db_at_once_do_not_clash(db):
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(lambda _: store.get('x'), range(32))) == [None] * 32


def test_collected_notifications_go_through_the_main_queue(db, monkeypatch):
    from database import database_writing
    sent = []
    monkeypatch.setattr(database_writing, 'add_to_collected_notifications', sent.append)
    store.add('m1', artist='Avicii', title='Stories', year='2015')
    store.update('m1', quality='flac')
    worker.notify_collected(store.get('m1'), ['Waiting for Love', 'Talk to Myself'])
    assert [(n['type'], n['title'], n['year'], n['version'], n['new_state']) for n in sent] == [
        ('music', 'Avicii - Stories', '2015', 'FLAC', 'Collected')]  # a whole album: one
    sent.clear()
    store.add('x-2', artist='A', title='B', only=['S1', 'S2'])
    worker.notify_collected(store.get('x-2'), ['S1', 'S2'])
    assert [n['title'] for n in sent] == ['A - S1', 'A - S2'] and sent[0]['year'] == ''
    sent.clear()
    worker.notify_collected(store.get('x-2'), [])  # nothing new (a release replaced): no notification
    assert sent == []


def test_music_notifications_format():
    from routes.notifications import format_notification_content
    out = format_notification_content([{'type': 'music', 'title': 'Avicii - Stories', 'year': '2015', 'version': 'FLAC',
                                        'new_state': 'Collected'},
                                       {'type': 'music', 'title': 'A - S1', 'year': '', 'version': '', 'new_state': 'Collected'}],
                                      'discord')
    assert '🎵 **Avicii - Stories** (2015) [FLAC] → Collected' in out and '🎵 **A - S1** → Collected' in out


def test_album_details_survive_a_restart(db, monkeypatch):
    from music import catalog
    calls = []
    monkeypatch.setattr(catalog, '_mb', lambda path, **k: calls.append(path) or (
        {'id': 'g1', 'title': 'B', 'artist-credit': [{'name': 'A', 'artist': {'id': 'a1'}}], 'first-release-date': '2001'}
        if path.startswith('release-group') else {'releases': [{'status': 'Official', 'date': '2001',
                                                               'media': [{'tracks': [{'position': 1, 'title': 'S'}]}]}]}))
    monkeypatch.setattr(catalog, '_cache', {})
    store.add('seed', artist='x', title='y')  # music.db exists (it is never made for a lookup alone)
    assert catalog.details('g1')['tracks'][0]['title'] == 'S' and len(calls) == 2
    catalog._cache.clear()  # a restart
    assert catalog.quick_details('g1')['title'] == 'B' and catalog.details('g1')['title'] == 'B' and len(calls) == 2


def test_library_album_opens_without_musicbrainz(db, monkeypatch):
    from flask import Flask
    from music import catalog
    from routes import music_routes
    monkeypatch.setattr(catalog, '_cache', {})
    warmed = []
    monkeypatch.setattr(music_routes, '_warm_details', warmed.append)
    monkeypatch.setattr(catalog, 'details', lambda m: pytest.fail('no MusicBrainz call for a library album'))
    mbid = '5990b23f-6412-3eaf-989c-a4831f4f95f7'
    store.add(mbid, artist='Nine Inch Nails', title='The Slip', year='2008')
    store.update(mbid, tracks=[{'title': '999,999', 'n': 1}])
    app = Flask(__name__)
    with app.test_request_context(f'/music/api/album?mbid={mbid}'):
        resp = music_routes.album.__wrapped__() if hasattr(music_routes.album, '__wrapped__') else music_routes.album()
    d = resp.get_json()
    assert d['success'] and d['album']['title'] == 'The Slip' and d['album']['tracks'][0]['title'] == '999,999'
    import time as _t
    _t.sleep(0.2)
    assert warmed == [mbid]


class _WholeTorrentProvider:
    """A TorBox/AllDebrid/Premiumize/Debrid-Link stand-in: whole torrents, no file selection."""
    supports_mount_links = True
    MUSIC_READY_WAIT = 0

    def __init__(self, files, cached=True):
        self.files, self.cached, self.removed, self.added = files, cached, [], []

    def add_torrent(self, magnet):
        self.added.append(magnet)
        return 't1'

    def mount_files(self, tid):
        return ('Album', [{'name': n, 'size': 1, 'file_id': str(i)} for i, n in enumerate(self.files)]) if self.cached else None

    def remove_torrent(self, tid, reason=None):
        self.removed.append(tid)


def _base_add_music(p, *a, **k):
    from debrid.base import DebridProvider
    return DebridProvider.add_music(p, *a, **k)


def test_other_debrid_services_add_cached_music(monkeypatch):
    seen = []
    p = _WholeTorrentProvider(['Album/01 One.flac', 'Album/02 Two.flac', 'Album/cover.jpg'])
    assert _base_add_music(p, 'magnet:?xt=urn:btih:' + 'a' * 40, seen.append) == 't1' and seen == ['t1'] and p.removed == []
    p = _WholeTorrentProvider(['Album/01 One.flac'], cached=False)  # still downloading on the service: not cached
    assert _base_add_music(p, 'magnet:x', seen.append) is None and p.removed == ['t1']
    p = _WholeTorrentProvider(['Movie/movie.mkv'])  # no audio
    assert _base_add_music(p, 'magnet:x', seen.append) is None and p.removed == ['t1']
    p = _WholeTorrentProvider(['Pack/01 Other.mp3'])  # a pack without the wanted song
    assert _base_add_music(p, 'magnet:x', seen.append, wanted=lambda paths: []) is None and p.removed == ['t1']
    p = _WholeTorrentProvider(['Pack/01 Levels.mp3'])
    assert _base_add_music(p, 'magnet:x', seen.append, wanted=lambda paths: paths[:1]) == 't1' and p.removed == []


def test_music_uses_any_debrid_service_the_mount_can_stream(monkeypatch):
    import debrid
    monkeypatch.setattr(worker.mounts, 'get', lambda: object())
    tb = SimpleNamespace(supports_mount_links=True)
    monkeypatch.setattr(debrid, 'get_grab_providers', lambda: [SimpleNamespace(), tb])
    assert worker._debrid() is tb


def test_song_search_uses_apple_search(monkeypatch):
    from music import catalog
    monkeypatch.setattr(catalog, '_cache', {})
    asked = []
    monkeypatch.setattr(catalog, '_get', lambda url, **p: asked.append((url, p)) or {'results': [
        {'artistName': 'Dax', 'trackName': 'Depression', 'collectionName': 'Depression - Single', 'releaseDate': '2022-01-01T00:00:00Z',
         'artworkUrl100': 'https://a/100x100bb.jpg'},
        {'artistName': 'Dax', 'trackName': 'Depression', 'collectionName': 'Best Of', 'releaseDate': '2023'}]})
    out = catalog.search_songs('depression dax')
    assert out == [{'mbid': '', 'artist': 'Dax', 'title': 'Depression', 'year': '2022', 'kind': 'Song', 'song': True,
                    'album': 'Depression', 'cover': 'https://a/300x300bb.jpg'}]
    assert asked[0][1]['entity'] == 'song' and asked[0][1]['term'] == 'depression dax'


def test_same_version_tolerance_grows_for_long_songs():
    assert worker.same_version(262000 + 15000, 262000) and not worker.same_version(296000, 262000)  # Rusted Root: 34 s off
    assert worker.same_version(600000 + 35000, 600000)  # 10 min: 6 % = 36 s
    assert not worker.same_version(600000 + 40000, 600000)


def test_other_versions_are_kept_only_when_switched_on(monkeypatch):
    monkeypatch.setattr(worker, 'probe', lambda files: [{'file': f, 'title': '', 'ms': 296000} for f in files])
    songs = [{'title': 'Send Me On My Way', 'ms': 262000}]
    picked = {'Send Me On My Way': '/m/a.flac'}
    assert worker._verify(['/m/a.flac'], picked, songs) == {}
    others = {}
    assert worker._verify(['/m/a.flac'], picked, songs, others) == picked and others == {'Send Me On My Way': (296, 262)}
    monkeypatch.setattr(worker, 'probe', lambda files: [{'file': f, 'title': '', 'ms': 520000} for f in files])
    others = {}
    assert worker._verify(['/m/a.flac'], picked, songs, others) == {} and others == {}  # twice as long: another song


def test_imported_song_gets_its_year_from_the_isrc(db):
    from music import importer
    aid, _ = importer._song_album({'artist': 'Dax', 'title': 'Depression', 'year': '', 'cover': '', 'isrc': 'USUG12200123', 'ms': 249000})
    assert store.get(aid)['year'] == '2022'


def _bulk(body):
    from flask import Flask
    from routes import music_routes
    with Flask(__name__).test_request_context('/music/api/bulk', method='POST', json=body):
        resp = music_routes.bulk.__wrapped__()
        return (resp[0] if isinstance(resp, tuple) else resp).get_json()


def test_library_lists_the_import_songs_not_in_yet(db):
    song = {'artist': 'A', 'album': 'B', 'album_artist': '', 'isrc': ''}
    iid = store.add_import('Liked', [{**song, 'title': 'S1'}, {**song, 'title': 'S2'}, {**song, 'title': 'S3'}])
    store.set_songs(iid, [0], 'ready')
    retry.fail_songs(iid, [1])
    rows = store.open_songs()
    assert [(r['title'], r['state'], r['list']) for r in rows] == [('S2', 'failed', 'Liked'), ('S3', 'matched', 'Liked')]


def test_bulk_try_again_and_remove(db, conf, monkeypatch):
    from music import importer
    started, removed, imports = [], [], []
    monkeypatch.setattr(worker, 'start', started.append)
    monkeypatch.setattr(worker, 'remove', lambda mbid: removed.append(mbid) or store.delete(mbid))
    monkeypatch.setattr(importer, 'start', imports.append)
    store.add('m1', artist='A', title='B')
    retry.fail_album('m1', 'No matching release found.')
    store.update('m1', blacklisted=time.time(), next_try=0)
    store.add('m2', artist='C', title='D')
    store.update('m2', state=store.READY)
    song = {'artist': 'A', 'album': 'B', 'album_artist': '', 'isrc': ''}
    iid = store.add_import('Liked', [{**song, 'title': 'S1'}, {**song, 'title': 'S2'}])
    retry.fail_songs(iid, [0, 1])
    store.set_song_retry(iid, [0], 24, 0, time.time())  # blacklisted
    r = _bulk({'action': 'retry', 'albums': ['m1', 'm2'], 'songs': [[iid, 0]]})
    assert r['done'] == 2 and started == ['m1'] and imports == [iid]  # a whole album in the library is not searched again
    a = store.get('m1')
    assert a['state'] == store.WANTED and a['blacklisted'] == 0 and a['wakes'] == 0
    assert store.song_retries(iid, [0]) == {0: (0, 0)} and store.import_songs(iid, 'matched')[0]['pos'] == 0
    r = _bulk({'action': 'remove', 'albums': ['m2'], 'songs': [[iid, 1]]})
    assert r['done'] == 2 and removed == ['m2'] and [s['pos'] for s in store.import_songs(iid)] == [0]
    assert not _bulk({'action': 'nuke'})['success']


@pytest.mark.parametrize('release,artist,title,ok', [
    ('Black Tiger Sex Machine - Zombie vs O Fortuna [2019] FLAC', 'Black Tiger Sex Machine', 'Zombie x O Fortuna', True),
    ('Mark Van Dale & Enrico - Water Verve (DJ Quicksilver Remix) Vinyl FLAC', 'Mark Van Dale', 'Water Verve (Mixed) - DJ Quicksilver Remix', True),
    ('Axwell Λ Ingrosso - More Than You Know (2017) FLAC', 'Axwell /\\ Ingrosso', 'More Than You Know', True),
    ('mgk - Home with X Ambassadors & Bebe Rexha (2017) [FLAC]', 'mgk', 'Home', True),
    ('Nine Inch Nails - Ghosts V Together FLAC', 'Nine Inch Nails', 'Ghosts', False),
    ('Mark Van Dale & Enrico - Water Verve (Original Mix) FLAC', 'Mark Van Dale', 'Water Verve (Mixed) - DJ Quicksilver Remix', False),
    ('Some Band - Other Song - Water Verve FLAC', 'Mark Van Dale', 'Water Verve', False),
])
def test_usenet_and_torrent_names_match_like_people_write_them(release, artist, title, ok):
    from music import match
    assert match.matches(release, artist, title) is ok


def test_search_wordings_keep_the_remix(monkeypatch):
    qs = worker._queries('Mark Van Dale', 'Water Verve (Mixed) - DJ Quicksilver Remix')
    assert ('Mark Van Dale', 'water verve dj quicksilver remix') in qs  # "(Mixed)" is not searched; the remixer is


def test_artist_aliases_from_musicbrainz_are_kept(db, monkeypatch):
    from music import catalog
    asked = []
    monkeypatch.setattr(catalog, '_mb', lambda path, **k: asked.append(k['query']) or {'artists': [
        {'score': 100, 'name': 'Machine Gun Kelly', 'aliases': [{'name': 'MGK'}, {'name': 'mgk'}, {'name': 'Colson Baker'}]}]})
    store.add('seed', artist='x', title='y')
    assert catalog.artist_aliases('mgk') == ['Machine Gun Kelly', 'Colson Baker']  # "MGK" is mgk itself
    assert catalog.artist_aliases('mgk')[0] == 'Machine Gun Kelly' and len(asked) == 1  # kept in music.db


def test_a_torrent_search_outside_audio_when_audio_finds_nothing(db, monkeypatch):
    calls = []

    def search(a, b, any_category=False):
        calls.append(any_category)
        return [{'name': 'mgk - Home (2017) FLAC', 'bytes': 3e7, 'magnet': 'magnet:?xt=urn:btih:' + 'a' * 40, 'indexer': 'j', 'seeders': 9}] if any_category else []
    monkeypatch.setattr(worker, 'search_torrents', search)
    monkeypatch.setattr(worker, 'search_indexers', lambda a, b: [])
    monkeypatch.setattr(worker, 'unavailable', lambda: '')
    monkeypatch.setattr(worker, '_debrid', lambda: object())
    monkeypatch.setattr(worker, 'settings', lambda: {'source': 'debrid', 'quality': 'flac', 'library_path': '/l', 'fallback': True})
    monkeypatch.setattr(worker.catalog, 'artist_aliases', lambda n: [])
    monkeypatch.setattr(worker.mounts, 'get', lambda: SimpleNamespace(usenet=lambda: False))
    tried = []
    monkeypatch.setattr(worker, '_submit', lambda mount, mbid, r: tried.append(r['name']) or '')
    store.add('x-1', artist='mgk', title='Home', only=['Home'])
    store.update('x-1', tracks=[{'title': 'Home'}])
    worker._fetch('x-1')
    assert True in calls and tried == ['mgk - Home (2017) FLAC']
