"""Music page: discover and library. Playback is left to Plex / Plexamp."""

import logging
import os
import secrets
import threading
import time

from flask import Blueprint, abort, jsonify, render_template, request

from music import catalog, importer, jellyfin, retry, store, worker
from routes.models import admin_required
from utilities.settings import get_setting, set_setting

music_bp = Blueprint('music', __name__)
logger = logging.getLogger('music.page')


# Settings -> Music fills its library lists and the SeerrNG key from these, also while Music is off.
_SETTINGS_ENDPOINTS = {'music.plex_libraries', 'music.jellyfin_libraries', 'music.lidarr_key', 'music.qbit_test'}


@music_bp.before_request
def _only_when_enabled():
    if not worker.enabled() and request.endpoint not in _SETTINGS_ENDPOINTS:
        abort(404)


@music_bp.record_once
def _start_background(state):
    threading.Thread(target=_resume, args=(30,), daemon=True, name='music-resume').start()
    threading.Thread(target=worker.watch_downloads, daemon=True, name='music-downloads').start()


def _resume(wait=0):
    """After a restart, pick up what was interrupted (once Clyde is up: the mount asks it for debrid links)."""
    time.sleep(wait)
    try:
        if os.path.exists(store._path()) and worker.enabled():  # no music.db: music is not used
            worker.resume()
    except Exception:
        logger.exception('resuming after the restart failed')


def _fail(message, code=400):
    return jsonify({'success': False, 'error': message}), code


@music_bp.route('/')
@admin_required
def index():
    return render_template('music.html', page='discover', genres=catalog.GENRES)


@music_bp.route('/library')
@admin_required
def library_page():
    return render_template('music.html', page='library')


@music_bp.route('/artist/<mbid>')
@admin_required
def artist_page(mbid):
    if not catalog.MBID.match(mbid):
        abort(404)
    return render_template('music.html', page='artist', artist=mbid)


@music_bp.route('/api/artist/<mbid>')
@admin_required
def artist(mbid):
    if not catalog.MBID.match(mbid) or mbid == catalog.VARIOUS:
        return _fail('No page for this artist.', 404)
    try:
        return jsonify({'success': True, 'artist': catalog.artist(mbid)})
    except Exception as exc:
        return _fail(f'MusicBrainz did not answer ({type(exc).__name__}).', 502)


@music_bp.route('/api/artists')
@admin_required
def artists():
    q = request.args.get('q', '').strip()[:200]
    try:
        return jsonify({'success': True, 'artists': catalog.search_artists(q) if q else []})
    except Exception as exc:
        return _fail(f'MusicBrainz did not answer ({type(exc).__name__}).', 502)


@music_bp.route('/import')
@admin_required
def import_page():
    return render_template('music_import.html')


@music_bp.route('/api/discover/<row>')
@admin_required
def discover(row):
    try:
        if row == 'charts':
            albums = catalog.charts()
        elif row == 'new':
            albums = catalog.new_releases()
        elif row == 'songs':
            albums = catalog.popular_songs()
        elif row == 'singles':
            albums = catalog.top_singles()
        elif row == 'genre-songs' and request.args.get('q') in catalog.GENRES:
            albums = catalog.genre_songs(request.args['q'])
        elif row == 'genre' and request.args.get('q') in catalog.GENRES:
            albums = catalog.genre(request.args['q'])
        elif row == 'search' and request.args.get('q', '').strip():
            albums = catalog.search(request.args['q'].strip()[:200])
        elif row == 'search-songs' and request.args.get('q', '').strip():
            albums = catalog.search_songs(request.args['q'].strip()[:200])
        else:
            return _fail('unknown list', 404)
    except Exception as exc:
        return _fail(f'The music catalog did not answer ({type(exc).__name__}).', 502)
    return jsonify({'success': True, 'albums': albums})


@music_bp.route('/api/album')
@admin_required
def album():
    """?mbid=, or ?artist=&title= for chart entries."""
    mbid = request.args.get('mbid', '')
    try:
        if not mbid:
            found = catalog.resolve(request.args.get('artist', ''), request.args.get('title', ''))
            if not found:
                return _fail('MusicBrainz does not know this album yet.', 404)
            mbid = found[0]['mbid']
        mine = store.get(mbid)
        if mine and mbid.startswith(worker.DIRECT):
            return jsonify({'success': True, 'album': mine, 'mine': mine})
        if not catalog.MBID.match(mbid):
            return _fail('bad id')
        info = catalog.quick_details(mbid)
        if not info and mine and mine.get('tracks'):
            # In the library with its track list: shown at once; MusicBrainz's details load for next time.
            threading.Thread(target=_warm_details, args=(mbid,), daemon=True, name='music-details').start()
            return jsonify({'success': True, 'album': {**mine, 'artist_mbid': ''}, 'mine': mine})
        info = info or catalog.details(mbid)
        return jsonify({'success': True, 'album': info, 'mine': mine or worker.same_album(info['artist'], info['title'])})
    except Exception as exc:
        return _fail(f'MusicBrainz did not answer ({type(exc).__name__}).', 502)


def _album_for(mbid: str, song: str = '') -> dict:
    """The library entry for a manual search or pick: the album as it is, or a new one from the catalog."""
    mine = store.get(mbid)
    if mine:
        return mine
    if not catalog.MBID.match(mbid):
        raise ValueError('bad id')
    info = catalog.details(mbid)
    return {'mbid': mbid, 'artist': info['artist'], 'title': info['title'], 'year': info['year'], 'kind': info['kind'],
            'cover': info['cover'], 'tracks': info['tracks'], 'only': [song] if song else [], 'credit': '', 'tried': []}


@music_bp.route('/api/releases')
@admin_required
def releases():
    """Search releases (album panel): every matching release, ranked as the automatic search would try them."""
    mbid, song = request.args.get('mbid', ''), request.args.get('song', '').strip()
    why = worker.unavailable()
    if why and not (worker.unavailable_for_local() == '' and _local_on()):
        return _fail(why)
    try:
        album = _album_for(mbid, song)
    except ValueError:
        return _fail('bad id')
    except Exception as exc:
        return _fail(f'MusicBrainz did not answer ({type(exc).__name__}).', 502)
    if song and song not in [t['title'] for t in album['tracks']]:
        return _fail('That song is not on this album.')
    found = worker.search_releases(album, song)
    keep = ('name', 'indexer', 'quality', 'bytes', 'seeders', 'source', 'key', 'url', 'magnet', 'link', 'hash', 'dead', 'not_wanted',
            'chart', 'named', 'slsk', 'exact', 'free', 'queue', 'tracks')
    return jsonify({'success': True, 'releases': [{k: r[k] for k in keep if k in r} for r in found],
                    'local': _local_on(), 'debrid': worker.debrid_name(), 'artist': album['artist']})


@music_bp.route('/api/release-cached', methods=['POST'])
@admin_required
def release_cached():
    """Search releases: is this torrent cached on the debrid service? {cached: true|false|null, service}"""
    data = request.get_json(silent=True) or {}
    r = data.get('release') or {}
    magnet = str(r.get('magnet') or '')
    if not isinstance(r, dict) or not (magnet.startswith('magnet:') or str(r.get('link') or '').startswith(('http://', 'https://'))):
        return _fail('bad release')
    r = {**{k: r[k] for k in ('name', 'link', 'hash', 'key') if k in r}, 'magnet': magnet}
    cached = worker.release_cached(r, str(data.get('artist') or ''), str(data.get('song') or ''))
    return jsonify({'success': True, 'cached': cached, 'service': worker.debrid_name()})


def _local_on() -> bool:
    from music import local
    return local.can_download()


@music_bp.route('/api/use-release', methods=['POST'])
@admin_required
def use_release():
    """Fetch the album (or one song of it) from a release picked by hand."""
    data = request.get_json(silent=True) or {}
    mbid, song, r = str(data.get('mbid') or ''), str(data.get('song') or '').strip(), data.get('release') or {}
    if not isinstance(r, dict) or not r.get('name') or not r.get('key'):
        return _fail('Pick a release.')
    if r.get('source') == 'soulseek':
        p = r.get('slsk') or {}
        files = [{'filename': str(f.get('filename') or ''), 'size': int(f.get('size') or 0)} for f in p.get('files') or [] if isinstance(f, dict)]
        if not isinstance(p.get('username'), str) or not p['username'] or not files or not all(f['filename'] for f in files):
            return _fail('bad release')
        r = {'name': str(r['name']), 'key': str(r['key']), 'source': 'soulseek', 'quality': str(r.get('quality') or ''),
             'slsk': {'username': p['username'], 'files': files, 'name': str(p.get('name') or r['name']),
                      'quality': str(p.get('quality') or ''), 'exact': bool(p.get('exact'))}}
    elif r.get('source') == 'usenet':
        if not str(r.get('url') or '').startswith(('http://', 'https://')):
            return _fail('bad release')
        r = {k: r[k] for k in ('name', 'url', 'indexer', 'bytes', 'quality', 'key') if k in r}
    else:
        if not (str(r.get('magnet') or '').startswith('magnet:') or str(r.get('link') or '').startswith(('http://', 'https://'))):
            return _fail('bad release')
        r = {**{k: r[k] for k in ('name', 'link', 'indexer', 'bytes', 'quality', 'key', 'hash', 'seeders') if k in r},
             'magnet': str(r.get('magnet') or '')}
    try:
        album = _album_for(mbid, song)
    except ValueError:
        return _fail('bad id')
    except Exception as exc:
        return _fail(f'MusicBrainz did not answer ({type(exc).__name__}).', 502)
    if not store.get(mbid):
        store.add(mbid, **{k: album[k] for k in ('artist', 'title', 'year', 'kind', 'cover')}, only=album['only'])
        store.update(mbid, tracks=album['tracks'])
    elif song and album['only'] and song not in album['only']:
        store.update(mbid, only=album['only'] + [song], before=album['only'])
    elif not song and album['only']:
        store.update(mbid, only=[], before=album['only'])
    worker._useless.clear()  # picked by hand: nothing is skipped
    try:
        worker.use_release(mbid, r)
    except RuntimeError as exc:
        return _fail(f'Not now: {exc}.')
    return jsonify({'success': True, 'mbid': mbid})


def _warm_details(mbid):
    try:
        catalog.details(mbid)
    except Exception as exc:
        logger.debug('details of %s: %s', mbid, type(exc).__name__)


@music_bp.route('/api/library')
@admin_required
def library():
    progress = {d['mbid']: d['progress'] for d in store.downloads() if d.get('via') == 'local' and d.get('selected')}
    albums = [{**a, 'progress': progress[a['mbid']]} if a['mbid'] in progress else a for a in store.all_albums()]
    return jsonify({'success': True, 'albums': albums, 'requested': store.requested(), 'settings': worker.settings(),
                    'unavailable': worker.unavailable(), 'songs': store.open_songs()})


@music_bp.route('/api/bulk', methods=['POST'])
@admin_required
def bulk():
    """The Library's actions on a selection: {action: retry|remove, albums: [mbid], songs: [[import id, pos]]}.
    retry: searched again from the start (also takes it off the blacklist); remove: albums out of the library (links,
    mount job, downloads), songs off their import's list."""
    data = request.get_json(silent=True) or {}
    action = data.get('action')
    albums = [str(m) for m in data.get('albums') or [] if isinstance(m, str)][:2000]
    songs = [(int(i), int(p)) for i, p in (data.get('songs') or [])[:5000] if str(i).isdigit() and str(p).isdigit()]
    if action not in ('retry', 'remove'):
        return _fail('unknown action')
    done = 0
    for mbid in albums:
        a = store.get(mbid)
        if not a:
            continue
        if action == 'remove':
            worker.remove(mbid)
            done += 1
        elif a['state'] in (store.FAILED, store.READY) and (a['state'] == store.FAILED or a['only']):
            store.update(mbid, state=store.WANTED, error='', tried=[], wakes=0, next_try=0, blacklisted=0)
            worker.start(mbid)
            done += 1
    by_import = {}
    for iid, pos in songs:
        by_import.setdefault(iid, []).append(pos)
    for iid, positions in by_import.items():
        rows = {s['pos']: s for s in store.import_songs(iid)}
        positions = [p for p in positions if p in rows and rows[p]['state'] != 'ready']
        if not positions:
            continue
        if action == 'remove':
            for p in positions:  # a song being downloaded: its download goes too
                if rows[p]['state'] == 'downloading':
                    _drop_song_download(rows[p])
            store.delete_import_songs(iid, positions)
        else:
            positions = [p for p in positions if rows[p]['state'] != 'downloading']
            retry.reset_songs(iid, positions)
            store.set_songs(iid, positions, 'matched')
            if (store.get_import(iid) or {}).get('state') != 'fetching':
                store.set_import(iid, state='fetching', error='')
            importer.start(iid)
        done += len(positions)
    logger.info('Library: %s on %d items', action, done)
    return jsonify({'success': True, 'done': done})


def _drop_song_download(s: dict) -> None:
    """The entry a downloading import song is fetched under (importer._song_album), removed with its download."""
    import hashlib
    from music import match
    aid = worker.DIRECT + hashlib.sha1(repr(('pack', match.normalize(s['artist']), match.normalize(match.plain(s['title'])))).encode()).hexdigest()[:20]
    if store.get(aid):
        worker.remove(aid)


@music_bp.route('/api/request', methods=['POST'])
@admin_required
def request_album():
    data = request.get_json(silent=True) or {}
    mbid, song = data.get('mbid') or '', data.get('song')  # song: a title from the track list; none = the album
    if not mbid and data.get('artist') and data.get('title'):  # a chart card
        try:
            found = catalog.resolve(str(data['artist']), str(data['title']))
        except Exception as exc:
            return _fail(f'MusicBrainz did not answer ({type(exc).__name__}).', 502)
        if not found:
            return _fail('MusicBrainz does not know this album yet.', 404)
        mbid = found[0]['mbid']
    if not catalog.MBID.match(mbid) and not (mbid.startswith(worker.DIRECT) and store.get(mbid)):
        return _fail('bad id')
    why = worker.unavailable()
    if why:
        return _fail(why)
    if not store.get(mbid):
        try:
            worker.adopt(mbid, catalog.details(mbid))
        except RuntimeError:
            return _fail('Still fetching this one. Try again when it is done.')
        except Exception as exc:
            return _fail(f'MusicBrainz did not answer ({type(exc).__name__}).', 502)
    mine = store.get(mbid)
    if mine and mine['state'] in (store.WANTED, store.WORKING):
        return _fail('Still fetching this one. Try again when it is done.')
    if not mine:
        try:
            info = catalog.details(mbid)
        except Exception as exc:
            return _fail(f'MusicBrainz did not answer ({type(exc).__name__}).', 502)
        if song and song not in [t['title'] for t in info['tracks']]:
            return _fail('That song is not on this album.')
        store.add(mbid, only=[song] if song else [], **{k: info[k] for k in ('artist', 'title', 'year', 'kind', 'cover')})
    else:
        only = mine['only']
        if song and (only or mine['state'] == store.FAILED):
            if song not in [t['title'] for t in mine['tracks']]:
                return _fail('That song is not on this album.')
            only = list(dict.fromkeys(only + [song]))
        elif not song and not data.get('retry'):
            only = []
        worker._useless.clear()  # asked for by hand: nothing is skipped
        # A release that is already on the mount is linked again, not fetched again.
        store.update(mbid, only=only, before=mine['only'], state=store.WANTED, error='', tried=[], wakes=0, next_try=0, blacklisted=0)
    asked = store.get(mbid)
    logger.info('requested: %s - %s%s', asked['artist'], asked['title'], f' (song: {song})' if song else '')
    worker.start(mbid)
    return jsonify({'success': True, 'mbid': mbid})


@music_bp.route('/api/request-song', methods=['POST'])
@admin_required
def request_song():
    data = request.get_json(silent=True) or {}
    song = {k: str(data.get(k) or '').strip()[:300] for k in ('artist', 'title', 'album', 'cover', 'year')}
    if not song['artist'] or not song['title']:
        return _fail('artist and title are needed')
    why = worker.unavailable()
    if why:
        return _fail(why)
    worker._useless.clear()  # asked for by hand: nothing is skipped
    importer.request_song(song)
    return jsonify({'success': True})


@music_bp.route('/api/remove', methods=['POST'])
@admin_required
def remove_album():
    worker.remove((request.get_json(silent=True) or {}).get('mbid') or '')
    return jsonify({'success': True})


@music_bp.route('/api/plex-libraries')
@admin_required
def plex_libraries():
    try:
        plex, sections = worker.plex_sections()
    except Exception as exc:
        return _fail(f'Plex did not answer ({type(exc).__name__}).', 502)
    if not plex:
        return _fail('Plex is not set up in Clyde.')
    return jsonify({'success': True, 'server': plex.friendlyName, 'libraries': [
        {'key': str(s.key), 'title': s.title, 'folders': s.locations} for s in sections]})


@music_bp.route('/api/jellyfin-libraries')
@admin_required
def jellyfin_libraries():
    if not jellyfin.enabled():
        return jsonify({'success': True, 'enabled': False, 'libraries': []})
    try:
        return jsonify({'success': True, 'enabled': True, 'libraries': jellyfin.libraries()})
    except Exception as exc:
        return _fail(f'Jellyfin did not answer ({type(exc).__name__}).', 502)


@music_bp.route('/api/qbit-test', methods=['POST'])
@admin_required
def qbit_test():
    """Settings -> Music -> Local downloads: try the values in the form (not saved yet)."""
    from music import qbit
    data = request.get_json(silent=True) or {}
    cfg = {**qbit.settings(), **{k: str(data.get(k) or '').strip() for k in
                                 ('qbit_url', 'qbit_username', 'qbit_password', 'download_path', 'vpn_check_url', 'vpn_check_key')}}
    cfg.update(url=cfg['qbit_url'].rstrip('/'), username=cfg['qbit_username'], password=cfg['qbit_password'],
               path=cfg['download_path'].rstrip('/'), vpn_url=cfg['vpn_check_url'].rstrip('/'), vpn_key=cfg['vpn_check_key'])
    if not cfg['url']:
        return _fail('Enter the qBittorrent address.')
    try:
        version = qbit.Client(cfg['url'], cfg['username'], cfg['password']).version()
    except Exception as exc:
        return _fail(str(exc) if isinstance(exc, qbit.QbitError) else f'qBittorrent did not answer ({type(exc).__name__}).')
    parts = [f'qBittorrent {version}']
    if cfg['path'] and not os.path.isdir(cfg['path']):
        return _fail(f"qBittorrent {version} answers, but the download folder {cfg['path']} does not exist inside Clyde.")
    if str(data.get('slsk_url') or '').strip():
        from music import slsk
        scfg = {'url': str(data['slsk_url']).strip().rstrip('/'), 'key': str(data.get('slsk_key') or ''), 'path': '', 'on': True}
        try:
            parts.append(f'slskd {slsk.version(scfg)}' + ('' if slsk.connected(scfg) else ' (not logged in to Soulseek)'))
        except Exception as exc:
            return _fail(f'{parts[0]} answers, but slskd does not ({exc}).')
    if cfg['vpn_url']:
        ok, why = qbit.vpn_status(cfg)
        if not ok:
            return _fail(f'qBittorrent {version} answers, but {why}.')
        parts.append(f'VPN up ({why})' if why else 'VPN up')
    return jsonify({'success': True, 'message': ', '.join(parts) + '.'})


@music_bp.route('/api/lidarr-key', methods=['GET', 'POST'])
@admin_required
def lidarr_key():
    """The API key of routes/lidarr_routes.py; POST {"on": true} makes a new one, {"on": false} switches it off."""
    if request.method == 'POST':
        set_setting(worker.SECTION, 'lidarr_key', secrets.token_hex(16) if (request.get_json(silent=True) or {}).get('on') else '')
    return jsonify({'success': True, 'key': get_setting(worker.SECTION, 'lidarr_key', '') or ''})


# ---- Exportify imports ---------------------------------------------------------

@music_bp.route('/api/imports')
@admin_required
def imports():
    return jsonify({'success': True, 'imports': store.imports(), 'unavailable': worker.unavailable()})


@music_bp.route('/api/imports', methods=['POST'])
@admin_required
def import_upload():
    f = request.files.get('file')
    data = f.read(importer.MAX_FILE + 1) if f else b''
    if not data or len(data) > importer.MAX_FILE:
        return _fail('Choose an Exportify .csv or .zip file (up to 20 MB).')
    try:
        playlists = importer.parse(data, f.filename or 'Playlist')
    except importer.BadFile as exc:
        return _fail(str(exc))
    except Exception:
        return _fail('That file could not be read.')
    for name, songs in playlists.items():
        logger.info('import %s: %d songs', name, len(songs))
        importer.start(store.add_import(name, songs))
    return jsonify({'success': True, 'playlists': len(playlists)})


@music_bp.route('/api/imports/<int:iid>/<action>', methods=['POST'])
@admin_required
def import_action(iid, action):
    i = store.get_import(iid)
    if not i:
        return _fail('not found', 404)
    if action == 'start' and i['state'] in ('matched', 'paused', 'done'):
        why = worker.unavailable()
        if why:
            return _fail(why)
        if i['state'] == 'done':  # try the songs that could not be had again
            worker._useless.clear()
            for state in ('failed', 'nomatch'):
                positions = [s['pos'] for s in store.import_songs(iid, state)]
                retry.reset_songs(iid, positions)  # asked for by hand: a new start, no wakes used
                store.set_songs(iid, positions, 'matched')
        # Paused while matching: some songs were not looked up yet.
        store.set_songs(iid, [s['pos'] for s in store.import_songs(iid, 'new')], 'matched')
        store.set_import(iid, state='fetching', error='')
        importer.start(iid)
    elif action == 'pause' and i['state'] in ('matching', 'fetching'):
        store.set_import(iid, state='paused', error='Paused.')
    elif action == 'delete':  # the list only: its albums and the Plex playlist stay
        store.delete_import(iid)
    elif action == 'playlist':
        if not importer.build_playlist(iid):
            return _fail('Plex does not have all of the songs yet. Try again in a minute.')
    else:
        return _fail('not possible now')
    return jsonify({'success': True})


@music_bp.route('/api/imports/<int:iid>/missing')
@admin_required
def import_missing(iid):
    return jsonify({'success': True, 'songs': store.import_songs(iid, 'nomatch') + store.import_songs(iid, 'failed')})
