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
            'source': get_setting(SECTION, 'source', 'usenet') or 'usenet',
            'plex_library': str(get_setting(SECTION, 'plex_library', '') or '')}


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
    from music import importer
    importer.resume()


def _run(mbid: str) -> None:
    try:
        if store.get(mbid):
            _fetch(mbid)
    except Exception as exc:
        logger.exception('%s failed', mbid)
        store.update(mbid, state=store.FAILED, error=str(exc)[:300])
    finally:
        _active.discard(mbid)


def out_of_quota() -> bool:
    """Every usenet indexer has used its daily searches or grabs, and there is no debrid to fall back on."""
    from usenet import indexer_quota
    names = [n for n, c in (get_setting('Scrapers') or {}).items() if c.get('type') == 'Newznab' and c.get('enabled')]
    return bool(names) and not _debrid() and not any(
        indexer_quota.allow(n, 'api') and indexer_quota.allow(n, 'grab') for n in names)


def fetch_now(mbid: str) -> None:
    """start(), but in this thread (imports go one album at a time)."""
    if mbid not in _active:
        _active.add(mbid)
        _run(mbid)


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
            logger.warning('%s: search failed (%s)', name, type(exc).__name__)  # exc text holds the API key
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
            logger.warning('%s: search failed (%s)', name, type(exc).__name__)
    return sorted(out, key=lambda r: -r['seeders'])


def _submit(client, mbid: str, r: dict) -> str:
    """Put a release on the mount. Returns its job id, '' when it can't be had."""
    logger.info('trying %s (%s, %s)', r['name'], r['indexer'], r['quality'])
    if 'magnet' not in r:
        from usenet import indexer_quota
        if not indexer_quota.allow_url(r['url'], 'grab'):
            return ''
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
        logger.warning('%s: %s', r['name'], exc)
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
                logger.warning('removing %s from the debrid account failed: %s', job, exc)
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
    logger.info('%s - %s: %d matching releases', album['artist'], album['title'], len(found))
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
    picked = match.pick_songs(files, info['tracks'], album['only'] or [t['title'] for t in info['tracks']])
    if album['only']:
        missing = [t for t in album['only'] if t not in picked]
        # Adding to what is there must bring the new song; an import takes what a release has.
        if not picked or (missing and album['files']):
            logger.info('%s: songs not found in it: %s', body.get('name'), ', '.join(missing))
            return False
        files = list(picked.values())
        store.update(album['mbid'], only=[t for t in album['only'] if t in picked])
    elif not files or len(files) < info['min_tracks'] * 0.9:
        logger.info('%s: %d audio files, expected %d', body.get('name'), len(files), info['min_tracks'])
        return False
    if not store.get(album['mbid']):
        return False  # removed meanwhile; the caller deletes the job
    folder, links = link(album, files, cfg['library_path'])
    for path in set(album['files']) - set(links):  # the replaced release's links
        if os.path.islink(path):
            os.unlink(path)
    store.update(album['mbid'], state=store.READY, error='', folder=folder, files=links,
                 songs=[[t, os.path.join(folder, os.path.basename(f))] for t, f in picked.items()])
    logger.info('%s - %s: ready, %d tracks from %s', album['artist'], album['title'], len(links), body.get('name'))
    forget_in_plex(set(album['files']) - set(links))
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
    logger.info('%s - %s: removed', album['artist'], album['title'])
    forget_in_plex(set(album['files']))


def holds(section, path: str) -> bool:
    return any((path + '/').startswith(loc.rstrip('/') + '/') for loc in section.locations)


def plex_sections() -> tuple:
    """(server or None, its music libraries)"""
    from utilities.plex_functions.scan_cleanup import _file_management_plex
    plex = _file_management_plex()
    return plex, [s for s in plex.library.sections() if s.type == 'artist'] if plex else []


def plex_section(path: str) -> tuple:
    """(server, the music library for a path): the linked one, else the one that holds the path."""
    plex, sections = plex_sections()
    linked = settings()['plex_library']
    sections = [s for s in sections if holds(s, path)]
    return plex, next((s for s in sections if str(s.key) == linked), sections[0] if sections else None)


def link_library(key: str, path: str) -> str:
    """Make Plex library `key` ('new': create one) use the music folder; returns its key."""
    plex, sections = plex_sections()
    if not plex:
        raise ValueError('Plex is not set up in Clyde.')
    if key == 'new':
        name, n = 'Music', 2
        while name in [s.title for s in plex.library.sections()]:
            name, n = f'Music {n}', n + 1
        plex.library.add(name=name, type='artist', agent='tv.plex.agents.music', scanner='Plex Music', location=path,
                         language='en-US')
        logger.info('Plex library %s created for %s', name, path)
        return next(str(s.key) for s in plex_sections()[1] if s.title == name)
    section = next((s for s in sections if str(s.key) == key), None)
    if not section:
        raise ValueError('That Plex library does not exist any more.')
    if not holds(section, path):
        section.addLocations(path)
        logger.info('folder %s added to Plex library %s', path, section.title)
    return key


def plex_tracks(root: str) -> tuple:
    """(server, tracks) of the Plex music library that holds root."""
    plex, section = plex_section(root)
    return plex, section.searchTracks() if section else []


def forget_in_plex(paths: set) -> None:
    """Take removed tracks out of Plex. A scan can't: the folder is gone, and Plex keeps
    missing items until its trash is emptied. Only tracks whose every file is one of
    these links, and is really gone, are deleted."""
    paths = {p for p in paths if not os.path.lexists(p)}
    if not paths:
        return
    try:
        gone = 0
        for t in plex_tracks(os.path.dirname(min(paths)))[1]:
            files = [p.file for m in t.media for p in m.parts]
            if files and all(f in paths for f in files):
                t.delete()
                gone += 1
        logger.info('Plex: %d of %d removed tracks taken out of the library', gone, len(paths))
    except Exception as exc:
        logger.warning('Plex: removing tracks failed: %s', type(exc).__name__)


def scan_plex(folder: str) -> None:
    """Scan the folder in the Plex music library that holds it (if there is one)."""
    try:
        section = plex_section(folder)[1]
        if section:
            section.update(path=folder)
            return
        logger.info('no Plex music library contains %s', folder)
    except Exception as exc:
        logger.warning('Plex scan failed: %s', type(exc).__name__)
