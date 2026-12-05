"""Music page: discover and library. Playback is left to Plex / Plexamp."""

import gzip
import logging
import os
import secrets
import threading
import time
import uuid

from flask import Blueprint, abort, jsonify, render_template, request

from music import catalog, importer, jellyfin, store, worker
from routes.models import admin_required
from utilities.settings import get_setting, set_setting

music_bp = Blueprint('music', __name__)
logger = logging.getLogger('music.page')  # music.log


@music_bp.before_request
def _only_when_enabled():
    if not worker.enabled():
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


@music_bp.route('/settings')
@admin_required
def settings_page():
    return render_template('music_settings.html')


@music_bp.route('/logs')
@admin_required
def logs_page():
    return render_template('music_logs.html')


def _log_lines(count: int, level: str = 'ALL') -> list:
    """The newest lines of music.log and its rotated copies, oldest first."""
    path = os.path.join(os.environ.get('USER_LOGS', '/user/logs'), 'music.log')
    out = []
    for p in (path, f'{path}.1', f'{path}.2'):
        if len(out) >= count or not os.path.exists(p):
            break
        with open(p, encoding='utf-8', errors='replace') as f:
            out = [x.rstrip('\n') for x in f if x.strip() and (level == 'ALL' or f'| {level} |' in x)] + out
    return out[-count:]


@music_bp.route('/api/logs')
@admin_required
def logs():
    """music.log in the shape logs_page.js polls (like the mount log)."""
    lines = _log_lines(max(1, min(request.args.get('lines', 1000, type=int), 10000)), request.args.get('level', 'all').upper())
    resp = jsonify({'success': True, 'lines': lines, 'total': len(lines)})
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@music_bp.route('/api/logs/share', methods=['POST'])
@admin_required
def share_logs():
    """Upload music.log; the Logs page's status endpoint reports on the task."""
    from routes.log_viewer_routes import upload_tasks
    task_id = str(uuid.uuid4())
    upload_tasks[task_id] = {'status': 'collecting', 'progress': 10, 'url': None, 'error': None,
                             'message': 'Collecting music logs...', 'timestamp': time.time()}
    threading.Thread(target=_upload_log, args=(task_id,), daemon=True).start()
    return jsonify({'success': True, 'task_id': task_id, 'message': 'Music log upload started in background'})


def _upload_log(task_id):
    from routes.log_viewer_routes import upload_tasks, upload_to_paste_cnet
    from utilities.log_redaction import scrub
    task = upload_tasks[task_id]
    try:
        lines = [scrub(x) for x in _log_lines(200000)]
        if not lines:
            raise ValueError('nothing logged yet')
        task.update({'status': 'uploading_to_pastebin', 'progress': 50, 'message': 'Uploading music logs...'})
        url = upload_to_paste_cnet(gzip.compress('\n'.join(lines).encode('utf-8')), task_id, filename='music.log.gz')
        if not url:
            raise ValueError('paste.c-net.org returned no link')
        task.update({'status': 'completed', 'progress': 100, 'url': url, 'message': 'Music logs uploaded'})
    except Exception as exc:
        logger.warning('sharing the log failed: %s', exc)
        task.update({'status': 'failed', 'error': f'Music log upload failed: {exc}', 'message': 'Failed: music log upload error.'})
    task['timestamp'] = time.time()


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
        info = catalog.details(mbid)
        return jsonify({'success': True, 'album': info, 'mine': mine or worker.same_album(info['artist'], info['title'])})
    except Exception as exc:
        return _fail(f'MusicBrainz did not answer ({type(exc).__name__}).', 502)


@music_bp.route('/api/library')
@admin_required
def library():
    return jsonify({'success': True, 'albums': store.all_albums(), 'requested': store.requested(), 'settings': worker.settings(),
                    'unavailable': worker.unavailable()})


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
        store.update(mbid, only=only, before=mine['only'], state=store.WANTED, error='', tried=[])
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


@music_bp.route('/api/lidarr-key', methods=['GET', 'POST'])
@admin_required
def lidarr_key():
    """The API key of routes/lidarr_routes.py; POST {"on": true} makes a new one, {"on": false} switches it off."""
    if request.method == 'POST':
        set_setting(worker.SECTION, 'lidarr_key', secrets.token_hex(16) if (request.get_json(silent=True) or {}).get('on') else '')
    return jsonify({'success': True, 'key': get_setting(worker.SECTION, 'lidarr_key', '') or ''})


@music_bp.route('/api/settings', methods=['POST'])
@admin_required
def save_settings():
    data = request.get_json(silent=True) or {}
    path = str(data.get('library_path') or '').strip().rstrip('/')
    if path and (not os.path.isabs(path) or not os.path.isdir(path)):
        return _fail('The folder must be a full path that exists inside the Clyde container.')
    if data.get('quality') not in ('flac', 'hires', 'mp3'):
        return _fail('bad quality')
    if data.get('source') not in ('usenet', 'debrid'):
        return _fail('bad source')
    library = str(data.get('plex_library') or '')
    if library:
        if not path:
            return _fail('Choose a music folder for the Plex library.')
        try:
            library = worker.link_library(library, path)
        except ValueError as exc:
            return _fail(str(exc))
        except Exception as exc:
            logger.warning('linking the Plex library failed: %s', type(exc).__name__)
            return _fail(f'Plex refused the change ({type(exc).__name__}). Plex must see the same folder as Clyde.')
    jelly = str(data.get('jellyfin_library') or '')
    if jelly:
        if not path:
            return _fail('Choose a music folder for the Jellyfin library.')
        try:
            jelly = jellyfin.link_library(jelly, path)
        except ValueError as exc:
            return _fail(str(exc))
        except Exception as exc:
            logger.warning('linking the Jellyfin library failed: %s', type(exc).__name__)
            return _fail(f'Jellyfin refused the change ({type(exc).__name__}). It must see the same folder as Clyde.')
    set_setting(worker.SECTION, 'jellyfin_library', jelly)
    set_setting(worker.SECTION, 'plex_library', library)
    set_setting(worker.SECTION, 'fallback', bool(data.get('fallback', True)))
    set_setting(worker.SECTION, 'download', bool(data.get('download', False)))
    set_setting(worker.SECTION, 'knaben', bool(data.get('knaben', False)))
    set_setting(worker.SECTION, 'source', data['source'])
    set_setting(worker.SECTION, 'library_path', path)
    set_setting(worker.SECTION, 'quality', data['quality'])
    return jsonify({'success': True})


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
                store.set_songs(iid, [s['pos'] for s in store.import_songs(iid, state)], 'matched')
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
