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
    return render_template('music.html', genres=catalog.GENRES)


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
    mbid = (request.get_json(silent=True) or {}).get('mbid') or ''
    if not catalog.MBID.match(mbid):
        return _fail('bad id')
    why = worker.unavailable()
    if why:
        return _fail(why)
    if not store.get(mbid):
        try:
            info = catalog.details(mbid)
        except Exception as exc:
            return _fail(f'MusicBrainz did not answer ({type(exc).__name__}).', 502)
        store.add(mbid, **{k: info[k] for k in ('artist', 'title', 'year', 'kind', 'cover')})
    elif store.get(mbid)['state'] == store.FAILED:  # retry from scratch
        store.update(mbid, state=store.WANTED, error='', tried=[])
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
    set_setting(worker.SECTION, 'library_path', path)
    set_setting(worker.SECTION, 'quality', data['quality'])
    return jsonify({'success': True})
