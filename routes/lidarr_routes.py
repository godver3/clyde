"""A minimal Lidarr (API v1) in front of Clyde's Music library, so SeerrNG can send album requests to Clyde and
see which albums are there. Own API key (Settings -> Music); off without one and while Music is off.

Only what SeerrNG calls is answered. Quality, folders and profiles are Clyde's own settings: the profile and
root folder lists hold one entry each.
"""

import hmac
import logging
import zlib
from datetime import datetime, timezone

from flask import Blueprint, jsonify, request

from music import catalog, retry, store, worker
from utilities.settings import get_setting

lidarr_bp = Blueprint('lidarr', __name__)
logger = logging.getLogger('music.lidarr')


def _id(text: str) -> int:
    return zlib.crc32(text.lower().encode('utf-8')) & 0x7fffffff or 1


def _allowed() -> bool:
    key = str(get_setting(worker.SECTION, 'lidarr_key', '') or '')
    given = request.headers.get('X-Api-Key') or request.args.get('apikey') or ''
    return bool(key) and worker.enabled() and hmac.compare_digest(given.encode(), key.encode())


def _artist(name: str, mbid: str = '') -> dict:
    return {'id': _id(name), 'artistName': name, 'foreignArtistId': mbid, 'status': 'continuing', 'ended': False, 'artistType': '',
            'disambiguation': '', 'overview': '', 'cleanName': name.lower(), 'sortName': name, 'links': [], 'images': [], 'genres': [],
            'tags': [], 'monitored': True, 'monitorNewItems': 'none', 'qualityProfileId': 1, 'metadataProfileId': 1, 'ratings': {'votes': 0, 'value': 0},
            'tadbId': 0, 'discogsId': 0, 'added': '2000-01-01T00:00:00Z'}


def _album(a: dict, artist_mbid: str = '') -> dict:
    """An album in the library, or (without "state") one from the catalog."""
    there, whole = a.get('state') == store.READY, bool(a.get('state')) and not a.get('only')
    total = max(len(a.get('tracks') or []), len(a.get('files') or []) if whole else 0)
    have = (total if whole else min(len(a.get('files') or []), max(total - 1, 1))) if there else 0
    added = datetime.fromtimestamp(a.get('added_at') or 0, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    kinds = (a.get('kind') or 'Album').split(' / ')
    return {'id': _id(a['mbid']) if a.get('state') else 0, 'title': a['title'], 'foreignAlbumId': a['mbid'], 'titleSlug': a['mbid'], 'mbId': a['mbid'],
            'artistId': _id(a['artist']), 'artist': _artist(a['artist'], artist_mbid), 'artistName': a['artist'],
            # A failed album is not monitored, so that a new request searches again.
            'monitored': whole and a.get('state') != store.FAILED, 'anyReleaseOk': True, 'profileId': 1, 'duration': 0, 'albumType': kinds[0],
            'secondaryTypes': kinds[1:], 'mediumCount': 1, 'media': [], 'releases': [], 'genres': [], 'links': [], 'overview': '', 'disambiguation': '',
            'ratings': {'votes': 0, 'value': 0}, 'releaseDate': f"{a['year']}-01-01T00:00:00Z" if a.get('year') else None, 'added': added,
            'images': [{'url': a['cover'], 'coverType': 'cover'}] if a.get('cover') else [], 'remoteCover': a.get('cover') or '',
            'statistics': {'trackFileCount': have, 'trackCount': total, 'totalTrackCount': total, 'sizeOnDisk': 0,
                           'percentOfTracks': round(100 * have / total) if total else 0}}


def _library() -> list:
    return [a for a in store.all_albums() if catalog.MBID.match(a['mbid'])]


def _by_id(number: int):
    return next((a for a in _library() if _id(a['mbid']) == number), None)


def _lookup(term: str) -> list:
    mbid = term.partition(':')[2].strip().lower()
    if not term.lower().startswith('lidarr:') or not catalog.MBID.match(mbid):
        return []
    info = catalog.details(mbid)
    return [{'id': 1, 'mbId': mbid, 'foreignId': mbid, 'media_type': 'music', 'album': _album({**info, **(store.get(mbid) or {})}, info.get('artist_mbid', ''))}]


def _want(mbid: str):
    if not catalog.MBID.match(mbid):
        return jsonify({'message': 'foreignAlbumId is not a MusicBrainz album id'}), 400
    why = worker.unavailable()
    if why:
        return jsonify({'message': why}), 503
    info = worker.request_album(mbid)
    logger.info('requested by Seerr: %s - %s', info['artist'], info['title'])
    return jsonify(_album(store.get(mbid), info.get('artist_mbid', ''))), 201


@lidarr_bp.route('/api/v1/<path:path>', methods=['GET', 'POST', 'PUT', 'DELETE'])
def endpoint(path):
    if not _allowed():
        return jsonify({'error': 'Unauthorized'}), 401
    try:
        return _answer(request.method, path.strip('/').lower().split('/'))
    except Exception as exc:
        logger.warning('%s %s failed (%s)', request.method, path, type(exc).__name__)
        return jsonify({'message': f'Clyde could not answer ({type(exc).__name__})'}), 502


def _answer(method: str, parts: list):
    what, number = parts[0], int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    body = request.get_json(silent=True)
    body = body if isinstance(body, dict) else {}
    if what == 'album':
        album = _by_id(number) if number else None
        if number and not album:
            return jsonify({'message': 'NotFound'}), 404
        if method == 'POST':
            return _want(str(body.get('foreignAlbumId') or '').lower())
        if method == 'PUT' and album:
            return _want(album['mbid']) if body.get('monitored') else jsonify(_album(album))
        if method == 'DELETE' and album:
            logger.info('removed by Seerr: %s - %s', album['artist'], album['title'])
            worker.remove(album['mbid'])
            return jsonify({})
        if method == 'GET' and parts[1:] == ['lookup']:
            return jsonify([r['album'] for r in _lookup(request.args.get('term', ''))])
        if method == 'GET' and album:
            return jsonify(_album(album))
        mbid, artist = request.args.get('foreignAlbumId', '').lower(), request.args.get('artistId', type=int)
        return jsonify([_album(a) for a in _library() if (not mbid or a['mbid'] == mbid) and (not artist or _id(a['artist']) == artist)])
    if method == 'GET':
        if what == 'system':
            return jsonify({'appName': 'Lidarr', 'instanceName': 'Clyde', 'version': '2.9.6.4552', 'urlBase': '/lidarr'})
        if what == 'search':
            return jsonify(_lookup(request.args.get('term', '')))
        if what in ('qualityprofile', 'metadataprofile'):
            return jsonify([{'id': 1, 'name': 'Clyde'}])
        if what == 'rootfolder':
            path = worker.settings()['library_path']
            return jsonify([{'id': 1, 'name': 'Music', 'path': path, 'accessible': True, 'freeSpace': 0, 'totalSpace': 0, 'unmappedFolders': []}] if path else [])
        if what == 'artist':
            names = sorted({a['artist'] for a in _library()})
            if number:
                name = next((n for n in names if _id(n) == number), None)
                return jsonify(_artist(name)) if name else (jsonify({'message': 'NotFound'}), 404)
            return jsonify([_artist(n) for n in names])
        if what == 'track':
            album = _by_id(request.args.get('albumId', 0, type=int))
            have = {t for t, _ in album['songs']} if album else set()
            return jsonify([{'id': n, 'title': t['title'], 'trackNumber': str(t.get('n') or n), 'absoluteTrackNumber': n, 'mediumNumber': t.get('disc') or 1,
                             'duration': t.get('ms') or 0, 'hasFile': t['title'] in have} for n, t in enumerate(album['tracks'] if album else [], 1)])
        if what in ('queue', 'history', 'wanted'):
            return jsonify({'page': 1, 'pageSize': 10, 'totalRecords': 0, 'records': []})
        if what in ('tag', 'calendar', 'manualimport'):
            return jsonify([])
    if what == 'tag' and method == 'POST':
        return jsonify({'id': 1, 'label': str(body.get('label') or '')}), 201
    if what == 'command':
        if method == 'POST' and str(body.get('name')) == 'AlbumSearch':
            for album in filter(None, (_by_id(i) for i in body.get('albumIds') or [] if isinstance(i, int))):
                if album['state'] == store.FAILED:  # a search now counts as a wake; a blacklisted album waits its time
                    retry.wake_album(album['mbid'])
        return jsonify({'id': 1, 'name': str(body.get('name') or ''), 'status': 'completed', 'state': 'completed'}), 201 if method == 'POST' else 200
    return jsonify({'message': 'NotFound'}), 404
