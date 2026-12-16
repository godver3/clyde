"""Fetches requested albums and songs: search usenet and torrents, put the release on the built-in mount, link, scan Plex."""

import html
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from typing import List, Optional

from music import catalog, jellyfin, match, mounts, retry, store
from utilities.settings import get_setting

logger = logging.getLogger(__name__)
SECTION = 'Music'
TRIES_PER_QUALITY = 3  # so that bad FLACs do not use up the tries for the MP3s
IMPORT_WAIT = 600
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='music')
_active = set()
_active_lock = threading.Lock()
_useless = {}  # release (or release + song title) -> until when it is left out; music.db's skips keeps it over restarts
USELESS_FOR = 3600  # the mount could not use it, for no proven reason (a timeout)
NOT_CACHED_FOR = 86400  # not cached on the debrid account: caches change, but not by the minute
NOT_IN_IT_FOR = 30 * 86400  # opened, and the song is not in it
SEARCH_FOR = 86400  # a search's results are used again for this long: retries spend no indexer API hits
TORRENT_SEARCH_FOR = 2 * 3600  # torrent results carry seeder counts, which go stale
_fresh = threading.local()  # set by Search releases: search again, keep the new results


def _skip(key: str, seconds: float) -> None:
    until = time.time() + seconds
    _useless[key] = max(until, _useless.get(key, 0))
    store.set_skip(key, until)


def _skipped(keys: List[str]) -> set:
    now = time.time()
    return {k for k in keys if _useless.get(k, 0) > now} | store.skipped(keys, now)


def _hash(r: dict) -> str:
    found = re.search(r'btih:([0-9a-fA-F]{40})', r.get('magnet') or '')
    return (r.get('hash') or (found.group(1) if found else '')).lower()


def not_wanted(r: dict) -> bool:
    """On Clyde's Not Wanted lists, which films and shows use too (Debug -> disable_not_wanted_check switches them off)."""
    from database.not_wanted_magnets import is_magnet_not_wanted, is_nzb_guid_not_wanted, is_url_not_wanted
    if 'magnet' in r:
        h = _hash(r)
        return bool(h) and is_magnet_not_wanted(h)
    url = r.get('url') or ''
    return bool(url) and (is_url_not_wanted(url) or is_nzb_guid_not_wanted(url))


def _add_not_wanted(r: dict, name: str) -> None:
    """A release that failed for good goes on the Not Wanted list: its torrent hash, or its NZB's indexer guid."""
    from database import not_wanted_magnets as nw
    try:
        if 'magnet' in r:
            if _hash(r):
                nw.add_to_not_wanted(_hash(r))
        elif r.get('url'):
            nw.add_to_not_wanted_nzb_guid(r['url'])
    except Exception as exc:
        logger.warning('%s: adding it to the Not Wanted list failed (%s)', name, type(exc).__name__)


def forget_skips() -> None:
    _useless.clear()
    store.clear_skips()
DIRECT = 'x-'  # ids of albums known only from an import, not from MusicBrainz


def settings() -> dict:
    return {'library_path': (get_setting(SECTION, 'library_path', '') or '').rstrip('/'),
            'quality': get_setting(SECTION, 'quality', 'flac') or 'flac',
            'source': get_setting(SECTION, 'source', 'usenet') or 'usenet',
            'fallback': bool(get_setting(SECTION, 'fallback', True)),  # other qualities when there is none of the wanted one
            'knaben': bool(get_setting(SECTION, 'knaben', False)),
            'other_versions': bool(get_setting(SECTION, 'other_versions', False)),  # another version over none  # Knaben's search of public trackers, next to Jackett/Prowlarr
            'plex_library': str(get_setting(SECTION, 'plex_library', '') or ''),
            'jellyfin_library': str(get_setting(SECTION, 'jellyfin_library', '') or '')}


def _debrid() -> Optional[object]:
    """The first debrid account music can be added to: one the built-in mount or cli_mount can stream from
    (Real-Debrid, TorBox, AllDebrid, Premiumize, Debrid-Link)."""
    from debrid import get_grab_providers
    if not mounts.get():
        return None
    return next((p for p in get_grab_providers() if getattr(p, 'supports_mount_links', False)), None)


def enabled() -> bool:
    """Settings -> Music -> Enable Music. Never set: on for those who already chose a music folder."""
    on = get_setting(SECTION, 'enabled', None)
    return bool(get_setting(SECTION, 'library_path', '')) if on is None else bool(on)


def unavailable_for_local() -> str:
    """Why music can't be downloaded locally ('' when it can): no mount is needed for that."""
    if not enabled():
        return 'Music is switched off in Settings -> Music.'
    path = settings()['library_path']
    if not path or not os.path.isdir(path):
        return 'Set a music folder in Settings -> Music.'
    return ''


def unavailable() -> str:
    """Why music can't be fetched ('' when it can)."""
    if not enabled():
        return 'Music is switched off in Settings -> Music.'
    mount = mounts.get()
    if not mount or not (mount.usenet() or _debrid()):
        return 'Music needs the built-in mount or cli_mount, with usenet or a debrid service.'
    if mount.problem():
        return mount.problem()
    path = settings()['library_path']
    if not path:
        return 'Set a music folder in Settings -> Music.'
    if not os.path.isdir(path):
        return f'The music folder {path} does not exist.'
    return ''


def start(mbid: str) -> None:
    if _claim(mbid):
        _pool.submit(_run, mbid)


def _claim(mbid: str) -> bool:
    with _active_lock:
        if mbid in _active:
            return False
        _active.add(mbid)
        return True


def same_album(artist: str, title: str) -> Optional[dict]:
    """The album of that name in the library, whatever its id."""
    name = (match.normalize(artist), match.normalize(match.plain(title)))
    return next((a for a in store.all_albums()
                 if (match.normalize(a['artist']), match.normalize(match.plain(a['title']))) == name), None)


def adopt(mbid: str, info: dict, wait: float = 0) -> None:
    """An import may have fetched this album under an id of its own. Make that entry the MusicBrainz
    album, so it is not there twice (both would link into one folder)."""
    mine = same_album(info['artist'], info['title'])
    if not mine or not mine['mbid'].startswith(DIRECT) or store.get(mbid):
        return
    deadline, old = time.time() + wait, mine['mbid']
    while not _claim(old):  # being fetched
        if time.time() > deadline:
            raise RuntimeError('still being fetched')
        time.sleep(1)
    try:
        mine = store.get(old)
        if not mine:
            return
        titles = {t: match.song_on(info['tracks'], t) or t for t in [x['title'] for x in mine['tracks']]}
        store.rekey(old, mbid, titles, title=info['title'], year=info['year'], cover=info['cover'], kind=info['kind'],
                    tracks=info['tracks'], only=[titles.get(t, t) for t in mine['only']],
                    songs=[[titles.get(t, t), p] for t, p in mine['songs']])
    finally:
        _active.discard(old)


def request_album(mbid: str) -> dict:
    """Have the whole album (some of its songs, or a failed try, may be here already). Returns its catalog entry."""
    info = catalog.details(mbid)
    adopt(mbid, info)
    mine = store.get(mbid)
    if not mine:
        store.add(mbid, **{k: info[k] for k in ('artist', 'title', 'year', 'kind', 'cover')})
    elif mine['state'] in (store.WANTED, store.WORKING):
        if mine['only']:
            raise RuntimeError('some songs of it are being fetched right now')
        return info
    elif mine['only'] or mine['state'] == store.FAILED:  # asked for by hand: a new start, no wakes used
        store.update(mbid, only=[], before=mine['only'], state=store.WANTED, error='', tried=[], wakes=0, next_try=0, blacklisted=0)
    else:
        return info
    start(mbid)
    return info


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
        retry.fail_album(mbid, str(exc)[:200])
    finally:
        _active.discard(mbid)


def out_of_quota() -> bool:
    """Every usenet indexer has used its daily searches or grabs, and there is no debrid to fall back on."""
    from usenet import indexer_quota
    names = [n for n, c in (get_setting('Scrapers') or {}).items() if c.get('type') == 'Newznab' and c.get('enabled')]
    return bool(names) and not _debrid() and not any(
        indexer_quota.allow(n, 'api') and indexer_quota.allow(n, 'grab') for n in names)


_for_import = threading.local()  # set while an import fetches: its albums are looked into for songs


def fetch_now(mbid: str) -> None:
    """start(), but in this thread (imports go one album at a time)."""
    if _claim(mbid):
        _for_import.on = True
        try:
            _run(mbid)
        finally:
            _for_import.on = False


def search_indexers(artist: str, album: str) -> List[dict]:
    """All Newznab indexers at once."""
    q = match.query_text(f'{artist} {album}')
    sources = [(n, c) for n, c in (get_setting('Scrapers') or {}).items()
               if c.get('type') == 'Newznab' and c.get('enabled') and c.get('url') and c.get('api_key')]
    if not sources:
        return []
    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        return [r for found in pool.map(lambda s: _search_indexer_kept(s[0], s[1], q), sources) for r in found]


def _search_indexer_kept(name: str, cfg: dict, q: str) -> List[dict]:
    """One indexer's search, kept SEARCH_FOR when it answered: a retry spends no API hit, and one indexer that is
    out of API hits does not stop the others' results being kept."""
    cache = f'usenet:{name}:{q}'
    cached = store.cached_search(cache, time.time() - SEARCH_FOR)
    if cached is not None:
        return cached
    found = _search_indexer(name, cfg, q)
    if not isinstance(found, _Unanswered):
        store.keep_search(cache, found)
    return found


class _Unanswered(list):
    """An indexer's results when it did not answer (resting, out of API hits, an error): not kept as a search result."""


_resting: dict = {}  # indexer -> until when it is not searched: it said its request limit is reached


def _search_indexer(name: str, cfg: dict, q: str) -> List[dict]:
    from routes.api_tracker import api
    from usenet import indexer_quota
    out = []
    if not indexer_quota.allow(name, 'api') or time.time() < _resting.get(name, 0):
        return _Unanswered()
    url = cfg['url'].rstrip('/')
    url = url if url.endswith('/api') else url + '/api'
    try:
        r = api.get(url, timeout=30, params={'t': 'search', 'q': q, 'cat': '3000', 'limit': 100,
                                             'apikey': cfg['api_key'].strip()})
        error = re.search(r'<error\b[^>]*description="([^"]*)"', r.text[:2000])
        if r.status_code == 429 or error:  # "Request limit reached. Retry in 109 minutes."
            why = error.group(1) if error else f'HTTP {r.status_code}'
            wait = re.search(r'(\d+)\s*minute', why)
            _resting[name] = time.time() + (int(wait.group(1)) if wait else 60) * 60
            logger.warning('%s: %s; not searched until then', name, why)
            return _Unanswered()
        for item in ET.fromstring(r.content).iter('item'):
            enc = item.find('enclosure')
            link = (enc.get('url') if enc is not None else '') or item.findtext('link') or ''
            if link:
                size = enc.get('length') if enc is not None else 0
                out.append({'name': (item.findtext('title') or '').strip(), 'url': link,
                            'bytes': int(size or 0), 'indexer': name})
    except Exception as exc:
        status = getattr(getattr(exc, 'response', None), 'status_code', None)
        if status:  # the indexer refused (out of API hits, down): rest it instead of asking on every search
            _resting[name] = time.time() + 3600
            logger.warning('%s: search failed (HTTP %s); not searched for an hour', name, status)
        else:
            logger.warning('%s: search failed (%s)', name, type(exc).__name__)  # exc text holds the API key
        return _Unanswered(out)
    return out


def search_torrents(artist: str, album: str, any_category: bool = False) -> List[dict]:
    """any_category: also outside Audio (3000), for trackers that file music elsewhere; the names still decide."""
    from routes.api_tracker import api
    out, q = [], match.query_text(f'{artist} {album}')
    scrapers = [(n, c) for n, c in (get_setting('Scrapers') or {}).items()
                if c.get('type') in ('Jackett', 'Prowlarr') and c.get('enabled') and (c.get('url') or '').strip()]
    knaben = bool(get_setting(SECTION, 'knaben', False))
    knaben = knaben and not any_category  # Knaben is asked for Audio only, and was asked already
    cache = ('torrents-any:' if any_category else 'torrents:') + ','.join(sorted(n for n, _ in scrapers)) + (',knaben' if knaben else '') + ':' + q
    cached = None if getattr(_fresh, 'on', False) else store.cached_search(cache, time.time() - TORRENT_SEARCH_FOR)
    if cached is not None:
        for r in cached:  # a .torrent fetched since the search was kept
            if r.get('link') and not r.get('magnet'):
                r['magnet'] = _magnets.get(r['link'], ('',))[0]
        return cached
    answered = True
    for name, cfg in scrapers:
        kind, url = cfg.get('type'), (cfg.get('url') or '').rstrip('/')
        try:
            if kind == 'Jackett':
                params = {'apikey': cfg.get('api', ''), 'Query': q, **({} if any_category else {'Category[]': '3000'})}
                if cfg.get('enabled_indexers'):
                    params['Tracker[]'] = [t.strip() for t in cfg['enabled_indexers'].split(',') if t.strip()]
                rows = api.get(f'{url}/api/v2.0/indexers/all/results', params=params, timeout=60).json().get('Results') or []
                rows = [(r.get('Title'), r.get('Size'), r.get('MagnetUri'), r.get('InfoHash'), r.get('Seeders'), r.get('Link'))
                        for r in rows]
            else:
                rows = api.get(f'{url}/api/v1/search', headers={'X-Api-Key': cfg.get('api', '')}, timeout=60,
                               params={'query': q, 'type': 'search', **({} if any_category else {'categories': '3000'})}).json()
                rows = [(r.get('title'), r.get('size'), r.get('magnetUrl'), r.get('infoHash'), r.get('seeders'), r.get('downloadUrl'))
                        for r in rows if r.get('protocol') != 'usenet']
            for title, size, magnet, info_hash, seeders, link in rows:
                if not (magnet or '').startswith('magnet:'):
                    magnet = f'magnet:?xt=urn:btih:{info_hash}' if info_hash else ''
                # A tracker that gives no magnet (RuTracker): its .torrent, through Jackett/Prowlarr, when it is tried.
                link = '' if magnet or not (link or '').startswith('http') else link
                magnet = magnet or _magnets.get(link, ('',))[0]  # fetched before: its hash knows what is inside
                if magnet or link:  # seeders only count for a download (download_song): what is cached plays the same with none
                    out.append({'name': html.unescape(title or '').replace('\xa0', ' ').strip(), 'bytes': int(size or 0),
                                'magnet': magnet, 'indexer': name, 'seeders': int(seeders or 0), **({'link': link} if link else {})})
        except Exception as exc:
            logger.warning('%s: search failed (%s)', name, type(exc).__name__)
            answered = False
    if knaben:
        found = search_knaben(q)
        answered = answered and not isinstance(found, _Unanswered)
        out += found
    if answered:
        store.keep_search(cache, out)  # every source answered: kept, a retry uses it
    return out


KNABEN_URL = 'https://api.knaben.org/v1'
KNABEN_AUDIO = 1000000  # Audio, with MP3 (1001000) and Lossless (1002000) under it


def search_knaben(q: str) -> List[dict]:
    """Knaben (knaben.org): one search of many public trackers (The Pirate Bay, 1337x, Nyaa...), no account needed."""
    from routes.api_tracker import api
    try:
        resp = api.post(KNABEN_URL, timeout=30, json={
            'search_type': '100%', 'search_field': 'title', 'query': q, 'categories': [KNABEN_AUDIO],
            'order_by': 'seeders', 'order_direction': 'desc', 'size': 100, 'hide_unsafe': True, 'hide_xxx': True})
        resp.raise_for_status()
        hits = resp.json().get('hits') or []
    except Exception as exc:
        logger.warning('Knaben: search failed (%s)', type(exc).__name__)
        return _Unanswered()
    out = []
    for h in hits:
        magnet = h.get('magnetUrl') or ''
        if not magnet.startswith('magnet:'):
            magnet = f"magnet:?xt=urn:btih:{h['hash']}" if h.get('hash') else ''
        link = '' if magnet or not (h.get('link') or '').startswith('http') else h['link']
        magnet = magnet or _magnets.get(link, ('',))[0]
        if magnet or link:
            out.append({'name': html.unescape(h.get('title') or '').replace('\xa0', ' ').strip(), 'bytes': int(h.get('bytes') or 0),
                        'magnet': magnet, 'indexer': f"Knaben ({h.get('tracker') or '?'})", 'seeders': int(h.get('seeders') or 0),
                        **({'link': link} if link else {})})
    return out


_magnets: dict = {}  # a release's .torrent link -> (its magnet, when it was fetched)
MAGNET_RETRY = 3600  # a .torrent that could not be had is asked for again after this


def _magnet(r: dict) -> str:
    """The release's magnet. A tracker without magnets (RuTracker) has its .torrent fetched through Jackett/Prowlarr,
    which are logged in, only now that the release is tried: a search does not download a hundred torrent files."""
    if r.get('magnet') or not r.get('link'):
        return r.get('magnet') or ''
    magnet, when = _magnets.get(r['link'], ('', 0))
    if not magnet and time.time() - when > MAGNET_RETRY:
        from routes.api_tracker import api
        from debrid.common.torrent import torrent_to_magnet
        try:
            resp = api.get(r['link'], timeout=30, allow_redirects=False)
            if (resp.headers.get('Location') or '').startswith('magnet:'):
                magnet = resp.headers['Location']
            elif resp.status_code == 200 and resp.content[:1] == b'd':  # a bencoded .torrent
                with tempfile.NamedTemporaryFile(suffix='.torrent') as f:
                    f.write(resp.content)
                    f.flush()
                    magnet = torrent_to_magnet(f.name) or ''
            if not magnet:
                logger.info('%s: %s gave no torrent (HTTP %s)', r['name'], r['indexer'], resp.status_code)
        except Exception as exc:
            logger.info('%s: %s gave no torrent (%s)', r['name'], r['indexer'], type(exc).__name__)  # the link holds the API key
        _magnets[r['link']] = (magnet, time.time())
    r['magnet'] = magnet
    found = re.search(r'btih:([0-9a-fA-F]{40})', magnet)
    if found and not r.get('hash'):
        r['hash'] = found.group(1).lower()
    return magnet


def _queries(artist: str, title: str, first: str = '') -> List[tuple]:
    """Search wordings, each only when the last found nothing: the credit as the catalog spells it, its first artist,
    the title without guests and notes but with a remix's name ("water verve dj quicksilver remix"), then the bare
    title (the remix's name gone too; the length tells versions apart later)."""
    first, short = first or match.primary_artist(artist), ' '.join(match.bare(title))
    words = ' '.join(match.song_words(title))
    out, seen = [], set()
    for q in ((artist, title), (first, title), (first, words), (first, short)):
        key = tuple(match.normalize(' '.join(q)))
        if q[1] and key not in seen:
            seen.add(key)
            out.append(q)
    return out


def _submit(mount, mbid: str, r: dict) -> str:
    """Put a release on the mount. Returns its job id, '' when it can't be had."""
    logger.info('trying %s (%s, %s)', r['name'], r['indexer'], r['quality'])
    if 'magnet' not in r:
        from usenet import indexer_quota
        if not indexer_quota.allow_url(r['url'], 'grab'):
            return ''
        job = mount.add_nzb(r['url'], r['name'])
        if job:
            store.update(mbid, job_id=job)
        return job
    from utilities import mount_debrid
    p = _debrid()
    key = mount_debrid.provider_key(p)
    try:
        magnet = _magnet(r)
        tid = _patiently(lambda: p.add_music(magnet, lambda t: store.update(mbid, job_id=f'{key}-{t}'))) if magnet else None
        found = p.mount_files(tid) if tid else None
    except Exception as exc:
        logger.warning('%s: %s', r['name'], exc)
        tid = found = None
    job = f'{key}-{tid}' if tid else ''
    if found and mount.add_torrent(p, tid, found):
        return job
    if job:
        _drop(mount, job)
    store.update(mbid, job_id='')
    return ''


def _patiently(call):
    """Wait and try again when the debrid service says too many requests."""
    for wait in (10, 30, 0):
        try:
            return call()
        except Exception as exc:
            if '429' not in str(exc) or not wait:
                raise
            logger.info('the debrid service wants a pause: waiting %d s', wait)
            time.sleep(wait)


def _drop(mount, job: str) -> None:
    """Remove a release from the mount, and from the debrid account when it is a torrent (a local download: from
    qBittorrent, with its files)."""
    from music import local
    if local.job_hash(job):
        return local.forget(job)
    if job.startswith('slsk-'):
        return  # Soulseek: nothing on a mount or debrid account (its files: local.forget_soulseek_files)
    p, torrent_id = mounts._torrent(job)
    if p:
        try:
            p.remove_torrent(torrent_id, 'Removed from Music')
        except Exception as exc:
            logger.warning('removing %s from the debrid account failed: %s', job, exc)
    mount.drop(job)


def _fetch(mbid: str) -> None:
    album, cfg, mount = store.get(mbid), settings(), mounts.get()
    from music import local
    if not album['only'] and not album['job_id'] and local.first():  # Local downloads -> Order "first"
        logger.info('%s - %s: queued for qBittorrent (local downloads first)', album['artist'], album['title'])
        return local.queue(mbid)
    why = unavailable()
    if why:
        return retry.fail_album(mbid, why, counts=False)  # not searched: uses no wake
    store.update(mbid, state=store.WORKING, error='')
    if mbid.startswith(DIRECT):
        info = {'tracks': album['tracks'], 'min_tracks': 1}
    else:
        info = catalog.details(mbid)
        store.update(mbid, tracks=info['tracks'])
    old = album['job_id']  # an earlier release of this album, or one a restart interrupted
    if old:
        if _finish(mount, album, old, info, cfg):
            return
        if not album['files']:
            _drop(mount, old)
            old = ''
            store.update(mbid, job_id='')
    tried, seen = album['tried'], 0
    title, results, log = match.plain(album['title']), [], []
    sources = [search_indexers] if mount.usenet() else []
    if _debrid():
        sources.insert(0 if cfg['source'] == 'debrid' else len(sources), search_torrents)
    # The first source's releases in the wanted quality, then everything: a second
    # search (time, indexer API hits) only when the first had nothing that works.
    # credit: every artist, when the import file named them; artist is then exactly the first ("Earth, Wind & Fire").
    credit = album.get('credit') or album['artist']
    first = album['artist'] if album.get('credit') else match.primary_artist(album['artist'])
    for n, search in enumerate(sources, 1):
        # The credit as the catalog spells it, then its first artist, then without "(...)" and "- X Remix":
        # releases name fewer guests and indexers want every word. Each wording only when the last found nothing.
        for query in _queries(credit, title, first):
            results += search(*query)
            found = match.rank(results, first, title, info['min_tracks'], cfg['quality'], tried, credit=credit)
            if found:
                break
        # The artist under another name ("Machine Gun Kelly" for mgk; MusicBrainz's aliases).
        for alias in [] if found else catalog.artist_aliases(first)[:2]:
            for query in _queries(alias, title, alias)[1:3]:
                results += search(*query)
                found = match.rank(results, alias, title, info['min_tracks'], cfg['quality'], tried)
                if found:
                    logger.info('%s - %s: found under the artist name %s', album['artist'], album['title'], alias)
                    break
            if found:
                break
        if not found and search is search_torrents:  # trackers that file music outside Audio
            results += search_torrents(first, title, any_category=True)
            found = match.rank(results, first, title, info['min_tracks'], cfg['quality'], tried, credit=credit)
        if n < len(sources) or not cfg.get('fallback', True):
            found = [r for r in found if r['quality'] == cfg['quality']]
        # Per quality and per source: torrents that are not cached must not use up the tries for usenet.
        kinds = dict.fromkeys((r['quality'], 'magnet' in r) for r in found)
        found = [r for k in kinds for r in [x for x in found if (x['quality'], 'magnet' in x) == k][:TRIES_PER_QUALITY]]
        seen += len(found)
        keys = [r['key'] for r in found]
        # A song: also the releases already opened that did not have it.
        songs = album.get('only') or []
        out = store.dead(keys) | _skipped(keys + [k + t for k in keys for t in songs])
        found = [r for r in found if r['key'] not in out and not (songs and all(r['key'] + t in out for t in songs))
                 and not not_wanted(r)]
        log.append('torrents' if search is search_torrents else 'usenet')
        torrents = sum('magnet' in r for r in found)
        if found or n == len(sources):
            logger.info('%s - %s: searched %s, %s', album['artist'], album['title'], ' and '.join(log),
                        f'{torrents} torrents and {len(found) - torrents} usenet releases to try' if found else 'nothing to try')
        for r in found:
            if not store.get(mbid):
                return  # removed meanwhile
            job = _submit(mount, mbid, r)
            tried.append(r['key'])
            store.update(mbid, tried=tried)
            if not job:
                _skip(r['key'], NOT_CACHED_FOR if 'magnet' in r else USELESS_FOR)
                logger.info('%s: %s', r['name'], 'not cached on the debrid account' if 'magnet' in r else 'could not be added')
                continue
            store.update(mbid, release_name=r['name'], quality=r['quality'])
            if _finish(mount, store.get(mbid) or album, job, info, cfg, r['key'], r):
                if old:
                    _drop(mount, old)
                return
            _drop(mount, job)
            store.update(mbid, job_id='', release_name='')
    if old:  # keep what was there
        return store.update(mbid, state=store.READY, job_id=old, release_name=album['release_name'], only=album['before'],
                            quality=album['quality'], error='No release found for the addition.')
    # Nothing cached: qBittorrent downloads the album (opt-in), when it was asked for as an album (Discover, Seerr).
    # An import's own entries (DIRECT ids) look for songs: their songs go to qBittorrent one by one.
    if not album['only'] and not mbid.startswith(DIRECT) and not getattr(_for_import, 'on', False) and local.can_download():
        logger.info('%s - %s: nothing cached, queued for qBittorrent', album['artist'], album['title'])
        return local.queue(mbid)
    retry.fail_album(mbid, 'No complete release found.' if seen else 'No matching release found.')


# ---- manual search (Discover / Library: "Search releases") ----

def search_releases(album: dict, song: str = '') -> List[dict]:
    """Every release that matches, ranked as the automatic search would try them: for an album, its releases in
    the wanted quality first; for a song, releases known to hold it, then named after it (its own version first),
    then the artist's albums and packs; most seeders first in each. A release the mount failed for good, or on the
    Not Wanted list, is marked, not hidden."""
    from music import slsk
    scfg = slsk.settings()
    soulseek = _pool_search.submit(_soulseek_releases, scfg, album, song) if slsk.available(scfg) else None  # meanwhile
    _fresh.on = True  # what you see is a new search: current seeders
    try:
        out = _search_releases(album, song)
    finally:
        _fresh.on = False
    # Soulseek's own files: tried after the cached copies, before the torrents no one has cached.
    return out + (soulseek.result() if soulseek else [])


_pool_search = ThreadPoolExecutor(max_workers=2, thread_name_prefix='music-slsk-search')


def _soulseek_releases(scfg: dict, album: dict, song: str) -> List[dict]:
    from music import slsk
    try:
        results, found = [], []
        if song:
            ms = next((t.get('ms') or 0 for t in album.get('tracks') or [] if t['title'] == song), 0)
            for text, needs in slsk.song_queries(album['artist'], song):
                results = slsk.search(scfg, text)
                found = slsk.song_candidates(results, album['artist'], song, ms, settings()['quality'], True, needs)
                if found:
                    break
        else:
            found, _ = slsk.find_album(scfg, album['artist'], match.plain(album['title']), len(album.get('tracks') or []),
                                       settings()['quality'])
            results = [{'username': c['username'], 'free': True, 'queue': 0} for c in found]
    except Exception as exc:
        logger.info('Soulseek search for %s failed: %s', album['title'], exc)
        return []
    free = {r['username']: (r['free'], r['queue']) for r in results}
    return [{'name': c['name'], 'indexer': 'Soulseek: ' + c['username'], 'quality': c['quality'], 'source': 'soulseek',
             'bytes': sum(f['size'] for f in c['files']), 'key': 'slsk:' + c['username'] + ':' + c['files'][0]['filename'],
             'slsk': c, 'exact': c['exact'], 'free': free.get(c['username'], (False, 0))[0],
             'queue': free.get(c['username'], (False, 0))[1], 'tracks': len(c['files']), 'dead': False, 'not_wanted': False}
            for c in found[:40]]


def _search_releases(album: dict, song: str) -> List[dict]:
    cfg = settings()
    if song:
        first = match.primary_artist(album['artist'])
        found = match.holders(search_indexers(first, ' '.join(match.core(song))), first, song)
        found += _download_candidates({**album, 'only': [song], 'tried': [], 'year': album.get('year') or ''}, chart_packs=100)
        words = set(match.normalize(song))
        for r in found:
            name = set(match.normalize(r['name']))
            r.setdefault('named', words <= name)
            r.setdefault('other_version', bool(name & OTHER_VERSIONS - words))
            r.setdefault('has', False)
        found.sort(key=_song_order)
    else:
        title = match.plain(album['title'])
        credit = album.get('credit') or album['artist']
        first = album['artist'] if album.get('credit') else match.primary_artist(album['artist'])
        results, found = [], []
        for q in _queries(credit, title, first):
            results += search_indexers(*q) + (search_torrents(*q) if _debrid() or _local_on() else [])
            found = match.rank(results, first, title, max(1, len(album.get('tracks') or [])), cfg['quality'], [], credit=credit)
            if found:
                break
        order = {q: n for n, q in enumerate(dict.fromkeys(r['quality'] for r in found))}
        found.sort(key=lambda r: (order[r['quality']], -(r.get('seeders') or 0)))
    dead = store.dead([r['key'] for r in found])
    out, seen = [], set()
    for r in found:
        if r['key'] in seen:
            continue
        seen.add(r['key'])
        out.append({**r, 'source': 'torrent' if 'magnet' in r else 'usenet', 'dead': r['key'] in dead, 'not_wanted': not_wanted(r),
                    'chart': bool(r.get('chart'))})
    return out[:150]


def _local_on() -> bool:
    from music import local
    return local.can_download()


_cache_known: dict = {}  # torrent hash (+ song) -> (cached on the debrid service?, when it was checked)
CACHE_KNOWN_FOR = 6 * 3600


def debrid_name() -> str:
    p = _debrid()
    return getattr(p, 'PROVIDER_NAME', '') or (type(p).__name__.replace('Provider', '') if p else '')


def release_cached(r: dict, artist: str = '', song: str = '') -> Optional[bool]:
    """Whether the debrid service has this torrent's audio (the song's file, for a song) cached; None when it
    can't be told (no debrid service, no hash, the service is busy). Checked the way the automatic search does: the
    torrent is added for its audio and removed again. Remembered CACHE_KNOWN_FOR."""
    p = _debrid()
    if not p or 'magnet' not in r:
        return None
    magnet = _magnet(r)
    h = _hash({**r, 'magnet': magnet})
    if not h:
        return None
    key = h + (song or '')
    hit = _cache_known.get(key)
    if hit and time.time() - hit[1] < CACHE_KNOWN_FOR:
        return hit[0]
    wanted = (lambda paths: match.song_files(paths, artist, song)[:1]) if song else None
    with _add_lock:
        time.sleep(max(0, _last_add[0] + ADD_EVERY - time.time()))
        _last_add[0] = time.time()
    try:
        tid = _patiently(lambda: p.add_music(magnet, lambda t: None, wanted))
    except Exception as exc:
        logger.info('%s: cache check failed (%s)', r.get('name'), type(exc).__name__)
        return None
    if tid:
        try:
            p.remove_torrent(tid, 'Music: cache check')
        except Exception as exc:
            logger.debug('removing the cache-check torrent %s failed: %s', tid, exc)
    _cache_known[key] = (bool(tid), time.time())
    return bool(tid)


def use_release(mbid: str, r: dict) -> None:
    """Fetch the album (or its songs in `only`) from the release picked by hand, in the background. Streams when the
    mount can have it (usenet, or a torrent the debrid service has cached); a torrent no one has cached goes to
    qBittorrent when local downloads are on."""
    if not _claim(mbid):
        raise RuntimeError('it is being fetched right now')
    _pool.submit(_use_release, mbid, r)


def _use_release(mbid: str, r: dict) -> None:
    from music import local
    try:
        album, mount, cfg = store.get(mbid), mounts.get(), settings()
        if not album:
            return
        name = r.get('name') or ''
        if r.get('source') == 'soulseek':  # straight to that user
            store.update(mbid, state=store.DOWNLOADING, wakes=0, next_try=0, blacklisted=0, tried=[])
            local.queue(mbid)
            local.start_slsk_pick(mbid, r['slsk'])
            return
        store.update(mbid, state=store.WORKING, error='', wakes=0, next_try=0, blacklisted=0)
        logger.info('%s - %s: release picked by hand: %s (%s)', album['artist'], album['title'], name, r.get('indexer', ''))
        info = {'tracks': album['tracks'], 'min_tracks': 1 if album['only'] else max(1, int(len(album['tracks'] or []) * 0.9))}
        known = _cache_known.get(_hash({**r, 'magnet': r.get('magnet') or ''}) + (album['only'][0] if len(album['only']) == 1 else ''))
        uncached = bool(known) and known[0] is False and time.time() - known[1] < CACHE_KNOWN_FOR
        if mount and ('magnet' not in r or _debrid()) and not (uncached and local.can_download()):
            job = _submit(mount, mbid, r)
            if job:
                store.update(mbid, release_name=name, quality=r.get('quality') or '')
                if _finish(mount, store.get(mbid), job, info, cfg, r.get('key', ''), r):
                    return
                _drop(mount, job)
                store.update(mbid, job_id='', release_name='')
        if 'magnet' in r and local.can_download():
            store.update(mbid, tried=[])
            local.queue(mbid, pick=r)
            return
        store.update(mbid, state=store.FAILED, error=f'The release you picked could not be used: {name}'
                     + ('' if 'magnet' not in r else ' (not cached; switch on local downloads to download it)'))
    except Exception as exc:
        logger.exception('%s: the picked release failed', mbid)
        store.update(mbid, state=store.FAILED, error=str(exc)[:200])
    finally:
        with _active_lock:
            _active.discard(mbid)


PACK_TRIES = {'artist': 5, 'charts': 3}  # torrents looked into on the debrid account, per song
ADD_EVERY = 3  # seconds between those: the account's request limit is shared with movies and shows
_add_lock = threading.Lock()
_last_add = [0.0]


USENET_LOOKS = 3  # usenet releases opened per song: each one uses an indexer grab


def fetch_from_packs(mbid: str, artist: str, title: str, year: str = '') -> bool:
    """The last resort for one song (the album entry is there, with the song as its `only`): usenet releases that name
    the song (its single, a CD maxi, a remix EP), then torrents of the artist's albums and discographies, then the
    year's chart packs. The song's length decides whether a file is the right version. Torrent file lists are
    remembered: a pack is looked into once, not once per song."""
    if unavailable() or not _claim(mbid):
        return False
    mount, cfg = mounts.get(), settings()
    try:
        if mount.usenet() and _from_holders(mount, mbid, artist, title, cfg):
            return True
        if not _debrid():
            return False
        for kind, query in [('artist', artist)] + ([('charts', f'Billboard Hot 100 {year}')] if year else []):
            found, looks = match.packs(search_torrents(query, ''), artist, year if kind == 'charts' else ''), 0
            for r in found:
                known = store.listing(r['hash']) if r['hash'] else None
                if known is not None and not match.song_files(known, artist, title) or _skipped([r['key'] + title]) or not_wanted(r):
                    continue
                if looks >= PACK_TRIES[kind]:
                    break
                looks += 1
                album = store.get(mbid)
                if not album:
                    return False
                try:
                    if _from_pack(mount, album, r, artist, title, cfg):
                        return True
                except DebridBusy:
                    logger.info('%s - %s: the debrid service is busy, not looking further', artist, title)
                    return False
                _skip(r['key'] + title, NOT_CACHED_FOR)
            logger.info('%s - %s: not in the torrents for "%s" (%d found, %d opened)', artist, title, query, len(found), looks)
        return False
    finally:
        with _active_lock:
            _active.discard(mbid)


def _from_holders(mount, mbid: str, artist: str, title: str, cfg: dict) -> bool:
    first = match.primary_artist(artist)
    found = match.holders(search_indexers(first, ' '.join(match.core(title))), first, title)
    keys = [r['key'] for r in found]
    out = store.dead(keys) | _skipped(keys + [k + title for k in keys])
    found = [r for r in found if r['key'] not in out and r['key'] + title not in out and not not_wanted(r)][:USENET_LOOKS]
    for r in found:
        album = store.get(mbid)
        if not album:
            return False
        job = _submit(mount, mbid, r)
        if job:
            store.update(mbid, release_name=r['name'], quality=r['quality'], state=store.WORKING)
            if _finish(mount, store.get(mbid), job, {'tracks': album['tracks'], 'min_tracks': 1}, cfg, r['key'], r):
                return True
            _drop(mount, job)
            store.update(mbid, job_id='', release_name='')
        _skip(r['key'] + title, USELESS_FOR)  # a longer skip set by _finish (song not in it) stays
    logger.info('%s - %s: not in the usenet releases that name it (%d opened)', artist, title, len(found))
    return False


class DebridBusy(Exception):
    pass


def _from_pack(mount, album: dict, r: dict, artist: str, title: str, cfg: dict) -> bool:
    from utilities import mount_debrid
    p, mbid = _debrid(), album['mbid']
    key, inside = mount_debrid.provider_key(p), []

    def wanted(paths):
        inside.append(paths)
        if r['hash']:
            store.keep_listing(r['hash'], paths)
        return match.song_files(paths, artist, title)
    with _add_lock:
        time.sleep(max(0, _last_add[0] + ADD_EVERY - time.time()))
        _last_add[0] = time.time()
    try:
        magnet = _magnet(r)
        tid = p.add_music(magnet, lambda t: store.update(mbid, job_id=f'{key}-{t}'), wanted) if magnet else None
        found = p.mount_files(tid) if tid else None
    except Exception as exc:
        if '429' in str(exc):
            raise DebridBusy() from exc
        logger.info('%s: %s', r['name'], exc)
        tid = found = None
    job = f'{key}-{tid}' if tid else ''
    if found and mount.add_torrent(p, tid, found):
        store.update(mbid, release_name=r['name'], quality=r['quality'], state=store.WORKING)
        if _finish(mount, store.get(mbid), job, {'tracks': album['tracks'], 'min_tracks': 1}, cfg):
            return True
    elif inside and match.song_files(inside[0], artist, title):
        logger.info('%s: has the song, but it is not cached', r['name'])
    if job:
        _drop(mount, job)
    store.update(mbid, job_id='', release_name='')
    return False


# ---- downloads: qBittorrent on this machine (music/local.py) ----
WATCH_EVERY = 120


def watch_downloads() -> None:
    """Runs for as long as Clyde does."""
    while True:
        try:
            if enabled():
                check_downloads()
                retry.wake_due()
                from music import local
                local.sweep_seeding()
        except Exception:
            logger.exception('checking the downloads failed')
        time.sleep(WATCH_EVERY)


def check_downloads() -> None:
    """Move the local downloads on (music/local.py). A song an older version had Real-Debrid download (that feature
    is gone) goes to qBittorrent when local downloads are on, else it fails like any song not found."""
    from music import local
    rows = store.downloads()
    for d in [d for d in rows if d.get('via') != 'local']:
        album = store.get(d['mbid'])
        if not album:
            store.drop_download(d['mbid'])
        elif local.can_download(song=True):
            store.update(album['mbid'], tried=[], job_id='', release_name='')
            local.queue(album['mbid'], d['import_id'], d['pos'])
        else:
            store.drop_download(d['mbid'])
            _download_failed(album, d, 'no cached copy')
    local.check([d for d in store.downloads() if d.get('via') == 'local'])


OTHER_VERSIONS = {'remix', 'mix', 'live', 'acoustic', 'instrumental', 'karaoke', 'slowed', 'reverb', 'sped', 'cover', 'nightcore',
                  'remastered', 'demo', 'edit', 'version', 'rework', 'bootleg'}


def _download_candidates(album: dict, chart_packs: int = 0) -> List[dict]:
    """Torrents that may hold a song (music/local.py downloads only its file): those naming the artist, and the year's
    chart packs, with enough seeders; the ones known to hold the song first, then those named after it, the most
    seeders first."""
    from music.local import SEEDERS
    artist, title = album['artist'], album['only'][0]
    found = match.packs(search_torrents(artist, title) + search_torrents(artist, ''), artist)
    charts = match.packs(search_torrents(f"Billboard Hot 100 {album['year']}", ''), artist, album['year']) if album['year'] else []
    found += [{**r, 'chart': True} for r in charts]
    words, out = set(match.normalize(title)), {}
    for r in found:
        known = store.listing(r['hash']) if r['hash'] else None
        name = set(match.normalize(r['name']))
        if known is None and 'single' in name and not words <= name:
            continue  # another song's single: it never holds this one
        if (r['seeders'] < SEEDERS or r['hash'] in album['tried'] or r['key'] in album['tried']
                or known is not None and not match.song_files(known, artist, title) or not_wanted(r)):
            continue
        out.setdefault(r['hash'] or r['key'], {**r, 'has': known is not None, 'named': words <= name,
                                               'other_version': bool(name & OTHER_VERSIONS - words)})
    # Known to hold it, then named after it (its own version before remixes and live takes), then the artist's own
    # albums and discographies, then a few of the year's chart packs (a song that never charted is in none); the
    # most seeders first in each.
    ranked = sorted(out.values(), key=_song_order)
    return [r for n, r in enumerate(ranked) if r['has'] or not r.get('chart')
            or sum(1 for x in ranked[:n] if x.get('chart') and not x['has']) < (chart_packs or CHART_PACKS)]


CHART_PACKS = 5


def _song_order(r: dict) -> tuple:
    return (not r.get('has'), not r.get('named'), bool(r.get('other_version')), bool(r.get('chart')), 'magnet' not in r,
            -(r.get('seeders') or 0))


def _download_done(album: dict, d: dict) -> None:
    from music import importer
    store.drop_download(album['mbid'])
    store.set_songs(d['import_id'], [d['pos']], 'ready', album['mbid'], album['only'][0])
    i = store.get_import(d['import_id'])
    if i and i.get('kind') != 'requests':
        importer.build_playlist(d['import_id'])


def _download_failed(album: dict, d: dict, why: str) -> None:
    logger.info('%s - %s: %s', album['artist'], album['only'][0], why)
    retry.fail_songs(d['import_id'], [d['pos']])
    store.delete(album['mbid'])  # the import's list has the missing song; no failed albums in the library


def _finish(mount, album: dict, job: str, info: dict, cfg: dict, key: str = '', release: Optional[dict] = None) -> bool:
    """Wait for the import, check it is the whole album, link it. False: try another release.
    key: the release's, to mark it not wanted when the mount fails it for good (release: also on Clyde's Not Wanted list)."""
    deadline, name = time.time() + IMPORT_WAIT, album['release_name'] or job
    while True:
        state, files = mount.files(job, album['release_name'] or '')
        if state == mounts.READY:
            break
        if state == mounts.DEAD and key:
            why = getattr(mount, 'why', {}).pop(job, '')
            store.mark_dead(key, name, why)
            if release:
                _add_not_wanted(release, name)
            logger.info('%s: the mount failed it for good, marked not wanted (%s)', name, why[:200])
            return False
        if state in (mounts.GONE, mounts.DEAD) or time.time() > deadline:
            logger.info('%s: the mount could not use it (incomplete or packed)', name)
            if key:
                _skip(key, USELESS_FOR)
            return False
        time.sleep(0.5)
    wanted = [t for t in info['tracks'] if not album['only'] or t['title'] in album['only']]
    if album['mbid'].startswith(DIRECT):
        picked = match.pick_exact(files, wanted, f"{album.get('credit') or ''} {album['artist']} {album['title']}")
    elif files and sum(map(match.obfuscated, files)) * 2 > len(files):
        # Hashes for names: their order says nothing about the track order. The files' tags and lengths do.
        picked = match.pick_tagged(probe(files), wanted) if len(files) <= 200 else {}
        if not album['only']:
            files = list(picked.values())
    else:
        picked = match.pick_songs(files, info['tracks'], [t['title'] for t in wanted])
    others = {} if cfg.get('other_versions') else None
    if album['only']:  # single songs: make sure it is the right one, and look inside the files for the rest
        picked = _verify(files, picked, wanted, others)
    if album['only']:
        missing = [t for t in album['only'] if t not in picked]
        # Adding to what is there must bring the new song; an import takes what a release has.
        if not picked or (missing and album['files']):
            logger.info('%s: songs not found in it: %s. Its files: %s', name, ', '.join(missing),
                        '; '.join(os.path.basename(f) for f in sorted(files)[:25]))
            for t in missing if key else []:
                _skip(key + t, NOT_IN_IT_FOR)
            return False
        files = list(picked.values())
        store.update(album['mbid'], only=[t for t in album['only'] if t in picked])
    elif not files or len(files) < info['min_tracks'] * 0.9:
        logger.info('%s: %d audio files, expected %d', name, len(files), info['min_tracks'])
        return False
    if not store.get(album['mbid']):
        return False  # removed meanwhile; the caller deletes the job
    number = {t['title']: t.get('n') for t in info['tracks']}
    names = {f: safe_name(f"{int(number[t]):02d} - {t}" if number.get(t) else t) + os.path.splitext(f)[1]
             for t, f in picked.items() if match.obfuscated(f)}
    folder, links = link(album, files, cfg['library_path'], names)
    for path in set(album['files']) - set(links):  # the replaced release's links
        if os.path.islink(path):
            os.unlink(path)
    if album['folder'] and album['folder'] != folder:  # the album was renamed (year added)
        try:
            os.rmdir(album['folder'])  # only when empty
        except OSError:
            pass
    before = {t for t, _ in album.get('songs') or []}
    # Kept as another version (Accept other versions): said on the album, so it can be replaced by hand.
    note = '; '.join(f'{t}: another version ({a // 60}:{a % 60:02d}, wanted {w // 60}:{w % 60:02d})'
                     for t, (a, w) in (others or {}).items() if t in picked)
    store.update(album['mbid'], state=store.READY, error=note, folder=folder, files=links,
                 songs=[[t, os.path.join(folder, names.get(f) or os.path.basename(f))] for t, f in picked.items()])
    notify_collected(store.get(album['mbid']) or album, [t for t in picked if t not in before])
    logger.info('%s - %s: ready, %d tracks from %s', album['artist'], album['title'], len(links), name)
    forget_in_plex(set(album['files']) - set(links))
    scan_plex(folder)
    jellyfin.updated(folder)
    return True


QUALITY_LABEL = {'flac': 'FLAC', 'hires': '24-bit FLAC', 'mp3': 'MP3'}


def notify_collected(album: dict, new: List[str]) -> None:
    """Collected notifications, through the same queue as films and shows (each target's "Collected" switch applies).
    A whole album is one notification; songs of an import or a request are one each. Nothing when no song is new
    (a release replaced, links made again)."""
    if not new:
        return
    from database.database_writing import add_to_collected_notifications
    titles = [album['title']] if not album['only'] else new
    for title in titles:
        add_to_collected_notifications({
            'id': f"music:{album['mbid']}:{title}", 'type': 'music', 'title': f"{album['artist']} - {title}",
            'year': album.get('year') or '', 'version': QUALITY_LABEL.get(album.get('quality') or '', ''),
            'new_state': 'Collected', 'is_upgrade': False, 'filled_by_file': album.get('release_name') or ''})


def probe(files: List[str]) -> List[dict]:
    """[{'file', 'title', 'ms'}] from the files' tags; ffprobe reads only their start."""
    def one(path):
        try:
            out = subprocess.run(['ffprobe', '-v', 'quiet', '-print_format', 'json', '-show_format', path], capture_output=True, timeout=30).stdout
            fmt = json.loads(out or b'{}').get('format') or {}
            tags = {k.lower(): v for k, v in (fmt.get('tags') or {}).items()}
            return {'file': path, 'title': tags.get('title') or '', 'ms': int(float(fmt.get('duration') or 0) * 1000)}
        except Exception as exc:
            logger.info('%s could not be read (%s)', os.path.basename(path), type(exc).__name__)
            return {'file': path, 'title': '', 'ms': 0}
    with ThreadPoolExecutor(max_workers=6) as pool:
        return list(pool.map(one, files))


SAME_VERSION = 15000  # ms: copies of one recording differ by silence and fades, rarely more
SAME_VERSION_SHARE = 0.06  # ...or this share of a long song's length, when that is more
OTHER_VERSION_MOST = 0.25  # "Accept other versions": not more than this far off (a different song, not a version)


def same_version(real_ms: int, wanted_ms: int) -> bool:
    return abs(real_ms - wanted_ms) <= max(SAME_VERSION, wanted_ms * SAME_VERSION_SHARE)


def _verify(files: List[str], picked: dict, songs: List[dict], other_versions: Optional[dict] = None) -> dict:
    """Drop picks whose length is another version's, then find what is missing by the files' own tags.
    other_versions: given (Settings -> Music -> Accept other versions), another version not too far off is kept,
    and noted in it as {title: (its s, wanted s)}."""
    length = {s['title']: s.get('ms') or 0 for s in songs}
    check = {t: f for t, f in picked.items() if length.get(t)}
    real = {p['file']: p['ms'] for p in probe(list(check.values()))} if check else {}
    for title, f in check.items():
        if real[f] and not same_version(real[f], length[title]):
            near = abs(real[f] - length[title]) <= length[title] * OTHER_VERSION_MOST
            if other_versions is not None and near:
                other_versions[title] = (real[f] // 1000, length[title] // 1000)
                logger.info('%s: %s is another version (%d s, wanted %d s), kept: other versions are accepted', title,
                            os.path.basename(f), real[f] // 1000, length[title] // 1000)
                continue
            logger.info('%s: %s is another version (%d s, wanted %d s)', title, os.path.basename(f), real[f] // 1000, length[title] // 1000)
            picked = {t: x for t, x in picked.items() if t != title}
    missing = [s for s in songs if s['title'] not in picked]
    return {**picked, **match.pick_tagged(probe(files), missing)} if missing and len(files) <= 200 else picked


def safe_name(text: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', text).strip(' .')[:120] or '_'


def link(album: dict, files: List[str], root: str, names: Optional[dict] = None) -> tuple:
    """Artist/Album (Year)/track symlinks into the mount. names: a link name for a file whose own name is a hash."""
    names = names or {}
    name = f"{album['title']} ({album['year']})" if album.get('year') else album['title']
    folder = os.path.join(root, safe_name(album['artist']), safe_name(name))
    os.makedirs(folder, exist_ok=True)
    links = []
    for target in sorted(files):
        path = os.path.join(folder, names.get(target) or os.path.basename(target))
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
    if (album.get('job_id') or '').startswith('slsk-'):  # downloaded from Soulseek: those files are ours
        from music import local
        local.forget_soulseek_files(album['files'])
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
        mount = mounts.get()
        from music import local
        if mount or local.job_hash(album['job_id']):
            _drop(mount, album['job_id'])
    logger.info('%s - %s: removed', album['artist'], album['title'])
    forget_in_plex(set(album['files']))
    if folder:
        jellyfin.updated(folder, removed=True)


def holds(section, path: str) -> bool:
    return any((path + '/').startswith(loc.rstrip('/') + '/') for loc in section.locations)


def plex_configured() -> bool:
    from utilities.plex_functions.scan_cleanup import plex_connection_settings
    return all(plex_connection_settings())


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
    if not paths or not plex_configured():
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
    if not plex_configured():
        return
    try:
        section = plex_section(folder)[1]
        if section:
            section.update(path=folder)
            return
        logger.info('no Plex music library contains %s', folder)
    except Exception as exc:
        logger.warning('Plex scan failed: %s', type(exc).__name__)
