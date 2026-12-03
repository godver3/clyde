"""Fetches requested albums and songs: search usenet and torrents, put the release on the built-in mount, link, scan Plex."""

import html
import logging
import os
import re
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from typing import List, Optional

from music import catalog, match, store
from utilities.settings import get_setting

logger = logging.getLogger(__name__)
CATEGORY = 'music'
SECTION = 'Music'
MAX_TRIES = 5
IMPORT_WAIT = 600
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='music')
_active = set()


def settings() -> dict:
    return {'library_path': (get_setting(SECTION, 'library_path', '') or '').rstrip('/'),
            'quality': get_setting(SECTION, 'quality', 'flac') or 'flac',
            'source': get_setting(SECTION, 'source', 'usenet') or 'usenet'}


def _debrid() -> Optional[object]:
    """The first debrid account music can be added to (Real-Debrid for now)."""
    from debrid import get_grab_providers
    from utilities.mount_debrid import engine_holds_debrid
    if not engine_holds_debrid(get_setting):
        return None
    return next((p for p in get_grab_providers() if hasattr(p, 'add_music')), None)


def unavailable() -> str:
    """Why music can't be fetched ('' when it can)."""
    from usenet.builtin_client import BuiltinClient
    if not BuiltinClient().is_enabled() and not _debrid():
        return 'Music needs the built-in mount, with usenet or Real-Debrid.'
    path = settings()['library_path']
    if not path:
        return 'Set a music folder first.'
    if not os.path.isdir(path):
        return f'The music folder {path} does not exist.'
    return ''


def start(mbid: str) -> None:
    if mbid not in _active:
        _active.add(mbid)
        _pool.submit(_run, mbid)


def resume() -> None:
    """Pick up albums a restart interrupted."""
    for a in store.all_albums():
        if a['state'] in (store.WANTED, store.WORKING):
            start(a['mbid'])


def _run(mbid: str) -> None:
    try:
        if store.get(mbid):
            _fetch(mbid)
    except Exception as exc:
        logger.exception('[Music] %s failed', mbid)
        store.update(mbid, state=store.FAILED, error=str(exc)[:300])
    finally:
        _active.discard(mbid)


def search_indexers(artist: str, album: str) -> List[dict]:
    from routes.api_tracker import api
    from usenet import indexer_quota
    out = []
    q = ' '.join(match.normalize(f'{artist} {album}'))
    for name, cfg in (get_setting('Scrapers') or {}).items():
        if cfg.get('type') != 'Newznab' or not cfg.get('enabled') or not cfg.get('url') or not cfg.get('api_key'):
            continue
        if not indexer_quota.allow(name, 'api'):
            continue
        url = cfg['url'].rstrip('/')
        url = url if url.endswith('/api') else url + '/api'
        try:
            r = api.get(url, timeout=30, params={'t': 'search', 'q': q, 'cat': '3000', 'limit': 100,
                                                 'apikey': cfg['api_key'].strip()})
            for item in ET.fromstring(r.content).iter('item'):
                enc = item.find('enclosure')
                link = (enc.get('url') if enc is not None else '') or item.findtext('link') or ''
                if link:
                    size = enc.get('length') if enc is not None else 0
                    out.append({'name': (item.findtext('title') or '').strip(), 'url': link,
                                'bytes': int(size or 0), 'indexer': name})
        except Exception as exc:
            logger.warning('[Music] %s: search failed (%s)', name, type(exc).__name__)  # exc text holds the API key
    return out


def search_torrents(artist: str, album: str) -> List[dict]:
    from routes.api_tracker import api
    out, q = [], ' '.join(match.normalize(f'{artist} {album}'))
    for name, cfg in (get_setting('Scrapers') or {}).items():
        kind, url = cfg.get('type'), (cfg.get('url') or '').rstrip('/')
        if kind not in ('Jackett', 'Prowlarr') or not cfg.get('enabled') or not url:
            continue
        try:
            if kind == 'Jackett':
                params = {'apikey': cfg.get('api', ''), 'Query': q, 'Category[]': '3000'}
                if cfg.get('enabled_indexers'):
                    params['Tracker[]'] = [t.strip() for t in cfg['enabled_indexers'].split(',') if t.strip()]
                rows = api.get(f'{url}/api/v2.0/indexers/all/results', params=params, timeout=60).json().get('Results') or []
                rows = [(r.get('Title'), r.get('Size'), r.get('Seeders'), r.get('MagnetUri'), r.get('InfoHash')) for r in rows]
            else:
                rows = api.get(f'{url}/api/v1/search', headers={'X-Api-Key': cfg.get('api', '')}, timeout=60,
                               params={'query': q, 'categories': '3000', 'type': 'search'}).json()
                rows = [(r.get('title'), r.get('size'), r.get('seeders'), r.get('magnetUrl'), r.get('infoHash'))
                        for r in rows if r.get('protocol') != 'usenet']
            for title, size, seeders, magnet, info_hash in rows:
                if not (magnet or '').startswith('magnet:'):
                    magnet = f'magnet:?xt=urn:btih:{info_hash}' if info_hash else ''
                if magnet and seeders:
                    out.append({'name': html.unescape(title or '').replace('\xa0', ' ').strip(), 'bytes': int(size or 0),
                                'magnet': magnet, 'seeders': seeders, 'indexer': name})
        except Exception as exc:
            logger.warning('[Music] %s: search failed (%s)', name, type(exc).__name__)
    return sorted(out, key=lambda r: -r['seeders'])


def _submit(client, mbid: str, r: dict) -> str:
    """Put a release on the mount. Returns its job id, '' when it can't be had."""
    if 'magnet' not in r:
        job = client.add_nzb(r['url'], title=r['name'], category=CATEGORY) or ''
        if job:
            store.update(mbid, job_id=job)
        return job
    from utilities import mount_debrid
    p = _debrid()
    key = mount_debrid.provider_key(p)
    try:
        tid = p.add_music(r['magnet'], lambda t: store.update(mbid, job_id=f'{key}-{t}'))
        found = p.mount_files(tid) if tid else None
    except Exception as exc:
        logger.warning('[Music] %s: %s', r['name'], exc)
        tid = found = None
    job = f'{key}-{tid}' if tid else ''
    if found:
        code, _ = mount_debrid._register(client, key, {'id': tid}, job, *found)
        if code in (201, 409):  # 409: the account sync was faster
            return job
    if job:
        _drop(client, job)
    store.update(mbid, job_id='')
    return ''


def _drop(client, job: str) -> None:
    """Remove a release from the mount, and from the debrid account when it is a torrent."""
    from utilities import mount_debrid
    for p in mount_debrid.providers():
        key = mount_debrid.provider_key(p) + '-'
        if job.startswith(key):
            try:
                p.remove_torrent(job[len(key):], 'Removed from Music')
            except Exception as exc:
                logger.warning('[Music] removing %s from the debrid account failed: %s', job, exc)
            client._call('DELETE', f'/jobs/{job}')
            return
    client.remove_nzb_exact(job)


def _fetch(mbid: str) -> None:
    from usenet.builtin_client import BuiltinClient
    album, cfg, client = store.get(mbid), settings(), BuiltinClient()
    why = unavailable()
    if why:
        return store.update(mbid, state=store.FAILED, error=why)
    store.update(mbid, state=store.WORKING, error='')
    info = catalog.details(mbid)
    store.update(mbid, tracks=info['tracks'])
    old = album['job_id']  # an earlier release of this album, or one a restart interrupted
    if old:
        if _finish(client, album, old, info, cfg):
            return
        if not album['files']:
            _drop(client, old)
            old = ''
            store.update(mbid, job_id='')
    tried = album['tried']
    usenet = search_indexers(album['artist'], album['title']) if client.is_enabled() else []
    torrents = search_torrents(album['artist'], album['title']) if _debrid() else []
    results = torrents + usenet if cfg['source'] == 'debrid' else usenet + torrents
    found = match.rank(results, album['artist'], album['title'],
                       info['min_tracks'], cfg['quality'], tried)
    logger.info('[Music] %s - %s: %d matching releases', album['artist'], album['title'], len(found))
    for r in found[:MAX_TRIES]:
        if not store.get(mbid):
            return  # removed meanwhile
        job = _submit(client, mbid, r)
        tried.append(r['key'])
        store.update(mbid, tried=tried)
        if not job:
            continue
        store.update(mbid, release_name=r['name'], quality=r['quality'])
        if _finish(client, store.get(mbid) or album, job, info, cfg):
            if old:
                _drop(client, old)
            return
        _drop(client, job)
        store.update(mbid, job_id='', release_name='')
    if old:  # keep what was there
        return store.update(mbid, state=store.READY, job_id=old, release_name=album['release_name'], only=album['before'],
                            quality=album['quality'], error='No release found for the addition.')
    store.update(mbid, state=store.FAILED,
                 error='No complete release found.' if found else 'No matching release found.')


def _finish(client, album: dict, job: str, info: dict, cfg: dict) -> bool:
    """Wait for the import, check it is the whole album, link it. False: try another release."""
    from debrid.common import is_audio_file
    deadline = time.time() + IMPORT_WAIT
    while True:
        code, body = client._call('GET', f'/jobs/{job}', timeout=15)
        status = (body or {}).get('status')
        if code == 200 and status == 'ready' and body.get('path'):
            break
        if code == 404 or status == 'failed' or time.time() > deadline:
            return False
        time.sleep(2)
    files = [e['path'] for e in body.get('entries') or [] if is_audio_file(e['name'])]
    if album['only']:
        files = match.pick_songs(files, info['tracks'], album['only'])
        if not files:
            return False
    elif not files or len(files) < info['min_tracks'] * 0.9:
        logger.info('[Music] %s: %d audio files, expected %d', body.get('name'), len(files), info['min_tracks'])
        return False
    if not store.get(album['mbid']):
        return False  # removed meanwhile; the caller deletes the job
    folder, links = link(album, files, cfg['library_path'])
    for path in set(album['files']) - set(links):  # the replaced release's links
        if os.path.islink(path):
            os.unlink(path)
    store.update(album['mbid'], state=store.READY, error='', folder=folder, files=links)
    scan_plex(folder)
    return True


def safe_name(text: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', text).strip(' .')[:120] or '_'


def link(album: dict, files: List[str], root: str) -> tuple:
    """Artist/Album (Year)/track symlinks into the mount."""
    name = f"{album['title']} ({album['year']})" if album.get('year') else album['title']
    folder = os.path.join(root, safe_name(album['artist']), safe_name(name))
    os.makedirs(folder, exist_ok=True)
    links = []
    for target in sorted(files):
        path = os.path.join(folder, os.path.basename(target))
        if os.path.islink(path):
            os.unlink(path)
        if not os.path.exists(path):  # never replace a real file
            os.symlink(target, path)
            links.append(path)
    return folder, links


def remove(mbid: str) -> None:
    """Delete the album's symlinks and its mount job. Real files are never touched."""
    album = store.get(mbid)
    if not album:
        return
    store.delete(mbid)
    for path in album['files']:
        if os.path.islink(path):
            os.unlink(path)
    folder = album['folder']
    for d in (folder, os.path.dirname(folder or '')):
        try:
            if d:
                os.rmdir(d)  # only when empty
        except OSError:
            break
    if album['job_id']:
        from usenet.builtin_client import BuiltinClient
        _drop(BuiltinClient(), album['job_id'])
    if folder:
        scan_plex(folder)


def scan_plex(folder: str) -> None:
    """Scan the folder in the Plex music library that holds it (if there is one)."""
    try:
        from utilities.plex_functions.scan_cleanup import _file_management_plex
        plex = _file_management_plex()
        for s in plex.library.sections() if plex else []:
            if s.type == 'artist' and any(folder.startswith(loc.rstrip('/') + '/') for loc in s.locations):
                s.update(path=folder)
                return
        logger.info('[Music] no Plex music library contains %s', folder)
    except Exception as exc:
        logger.warning('[Music] Plex scan failed: %s', type(exc).__name__)
