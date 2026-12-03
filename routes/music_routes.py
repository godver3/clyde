"""Music page: discover and library. Playback is left to Plex / Plexamp."""

import os

from flask import Blueprint, jsonify, render_template, request

from music import catalog, store, worker
from routes.models import admin_required
from utilities.settings import set_setting

music_bp = Blueprint('music', __name__)
_resumed = False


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


@music_bp.route('/api/discover/<row>')
@admin_required
def discover(row):
    try:
        if row == 'charts':
            albums = catalog.charts()
        elif row == 'new':
            albums = catalog.new_releases()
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
        if not catalog.MBID.match(mbid):
            return _fail('bad id')
        return jsonify({'success': True, 'album': catalog.details(mbid), 'mine': store.get(mbid)})
    except Exception as exc:
        return _fail(f'MusicBrainz did not answer ({type(exc).__name__}).', 502)


@music_bp.route('/api/library')
@admin_required
def library():
    global _resumed
    if not _resumed:
        _resumed = True
        worker.resume()
    return jsonify({'success': True, 'albums': store.all_albums(), 'settings': worker.settings(),
                    'unavailable': worker.unavailable()})


@music_bp.route('/api/request', methods=['POST'])
@admin_required
def request_album():
    data = request.get_json(silent=True) or {}
    mbid, song = data.get('mbid') or '', data.get('song')  # song: a title from the track list; none = the album
    if not catalog.MBID.match(mbid):
        return _fail('bad id')
    why = worker.unavailable()
    if why:
        return _fail(why)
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
        # A release that is already on the mount is linked again, not fetched again.
        store.update(mbid, only=only, before=mine['only'], state=store.WANTED, error='', tried=[])
    worker.start(mbid)
    return jsonify({'success': True})


@music_bp.route('/api/remove', methods=['POST'])
@admin_required
def remove_album():
    worker.remove((request.get_json(silent=True) or {}).get('mbid') or '')
    return jsonify({'success': True})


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
    set_setting(worker.SECTION, 'source', data['source'])
    set_setting(worker.SECTION, 'library_path', path)
    set_setting(worker.SECTION, 'quality', data['quality'])
    return jsonify({'success': True})
