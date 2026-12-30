"""Album data: MusicBrainz (search, artists, track lists), Apple's public album charts (Discover)."""

import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Dict, List, Optional

import requests

_UA = {'User-Agent': 'music-client/1.0', 'Accept': 'application/json'}
_MB = 'https://musicbrainz.org/ws/2'
logger = logging.getLogger(__name__)
_cache: Dict[str, tuple] = {}
_kept: Optional[Dict[str, list]] = None  # the Discover lists: [loaded at, albums], also on disk
_refreshing = set()
_lock = threading.Lock()
_mb_lock = threading.Lock()
_mb_last = 0.0
MBID = re.compile(r'^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$')
GENRES = {'alternative': 20, 'classical': 5, 'country': 6, 'electronic': 7, 'funk': 15, 'hip hop': 18, 'jazz': 11,
          'latin': 12, 'metal': 1153, 'pop': 14, 'rock': 21, 'soundtrack': 16}  # Apple chart ids
NEW_DAYS = 60


def _cached(key: str, ttl: float, load):
    with _lock:
        hit = _cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    value = load()
    with _lock:
        if len(_cache) > 500:
            _cache.clear()
        _cache[key] = (time.time() + ttl, value)
    return value


def _kept_path() -> str:
    return os.path.join(os.environ.get('USER_DB_CONTENT', '/user/db_content'), 'music_discover.json')


def _keep(key: str, value, loaded_at: float) -> None:
    with _lock:
        _kept[key] = [loaded_at, value]
        try:
            with open(_kept_path() + '.tmp', 'w', encoding='utf-8') as f:
                json.dump(_kept, f)
            os.replace(_kept_path() + '.tmp', _kept_path())
        except OSError as exc:
            logger.warning('Discover cache not saved: %s', type(exc).__name__)


def _listed(key: str, ttl: float, load, quick=None):
    """A Discover list. It survives restarts, and an old one is shown at once while a new one loads in the
    background. quick: a faster stand-in for the very first time."""
    global _kept
    with _lock:
        if _kept is None:
            try:
                with open(_kept_path(), encoding='utf-8') as f:
                    _kept = json.load(f)
            except (OSError, ValueError):
                _kept = {}
        hit = _kept.get(key)
    if not hit:
        try:
            value = (quick or load)()
        except Exception:
            if not quick:
                raise
            value, quick = load(), None
        _keep(key, value, 0 if quick else time.time())
        hit = [0 if quick else time.time(), value]
    if time.time() - hit[0] > ttl:
        with _lock:
            start = key not in _refreshing
            _refreshing.add(key)
        if start:
            threading.Thread(target=_refresh, args=(key, load), daemon=True, name='music-discover').start()
    return hit[1]


def _refresh(key: str, load) -> None:
    try:
        value = load()
        if value:
            _keep(key, value, time.time())
    except Exception as exc:  # the old list stays; the next visit tries again
        logger.info('Discover list %s not refreshed (%s)', key, type(exc).__name__)
    finally:
        with _lock:
            _refreshing.discard(key)


def _get(url: str, **params):
    r = requests.get(url, params=params, headers=_UA, timeout=15)
    r.raise_for_status()
    return r.json()


def _mb(path: str, **params):
    """MusicBrainz allows one request per second."""
    global _mb_last
    with _mb_lock:
        wait = _mb_last + 1.05 - time.time()
        if wait > 0:
            time.sleep(wait)
        for attempt in range(6):
            try:
                return _get(f'{_MB}/{path}', fmt='json', **params)
            except requests.HTTPError as exc:  # 503 "server is busy" comes and goes
                if exc.response is None or exc.response.status_code != 503 or attempt == 5:
                    raise
                time.sleep(1.5 + attempt)
            finally:
                _mb_last = time.time()


def cover_url(mbid: str) -> str:
    return f'https://coverartarchive.org/release-group/{mbid}/front-250'


def _quote(text: str) -> str:
    return '"' + re.sub(r'(["\\])', r'\\\1', text) + '"'


def _credit(x: dict) -> str:
    return ''.join(c.get('name', '') + c.get('joinphrase', '') for c in x.get('artist-credit') or [])


def _album(g: dict, artist: str = '') -> dict:
    kinds = [g.get('primary-type') or ''] + list(g.get('secondary-types') or [])
    by = next((c['artist'].get('id', '') for c in g.get('artist-credit') or [] if c.get('artist')), '')
    return {'mbid': g['id'], 'artist': _credit(g) or artist, 'artist_mbid': by, 'title': g.get('title', ''),
            'year': (g.get('first-release-date') or '')[:4], 'kind': ' / '.join(k for k in kinds if k),
            'cover': cover_url(g['id'])}


def search(query: str) -> List[dict]:
    def load():
        return [_album(g) for g in _mb('release-group', query=query, limit=40).get('release-groups', [])]
    return _cached('s:' + query.lower(), 3600, load)


ALIASES_FOR = 30 * 86400


def artist_aliases(name: str) -> List[str]:
    """The artist's other names on MusicBrainz ("mgk" -> "Machine Gun Kelly"): the best match's own name when it
    differs, then its aliases. Kept in music.db for 30 days; [] when MusicBrainz does not answer."""
    from music import store
    key = 'alias:' + (name or '').lower().strip()
    if not key[6:]:
        return []
    try:
        hit = store.kept_details(key, time.time() - ALIASES_FOR)
    except Exception:
        hit = None
    if hit is not None:
        return hit.get('names') or []
    try:
        found = _mb('artist', query=f'artist:{_quote(name)} OR alias:{_quote(name)}', limit=3).get('artists') or []
    except Exception as exc:
        logger.debug('artist aliases of %s: %s', name, exc)
        return []
    best = next((a for a in found if int(a.get('score') or 0) >= 95), None)
    names = []
    if best:
        for n in [best.get('name')] + [x.get('name') for x in best.get('aliases') or []]:
            if n and n.lower() != name.lower() and n not in names and len(names) < 6:
                names.append(n)
    try:
        store.keep_details(key, {'names': names})
    except Exception:
        pass
    return names


def search_songs(query: str) -> List[dict]:
    """Songs as Discover song cards, from Apple's public search (fast, and it ranks "song artist" well, where
    MusicBrainz's free text did not); MusicBrainz finds the album when one is opened."""
    def load():
        rows = _get('https://itunes.apple.com/search', term=query, entity='song', limit=50, country='US').get('results') or []
        out, seen = [], set()
        for r in rows:
            artist, title = r.get('artistName') or '', r.get('trackName') or ''
            key = (artist.lower(), title.lower())
            if not artist or not title or key in seen:
                continue
            seen.add(key)
            album = re.sub(r'\s+-\s+(Single|EP)$', '', r.get('collectionName') or '')
            out.append({'mbid': '', 'artist': artist, 'title': title, 'year': (r.get('releaseDate') or '')[:4], 'kind': 'Song',
                        'song': True, 'album': album, 'cover': (r.get('artworkUrl100') or '').replace('100x100', '300x300')})
        return out
    return _cached('ss:' + query.lower(), 3600, load)


VARIOUS = '89ad4ac3-39f7-470e-963a-56509c546377'  # "Various Artists": hundreds of thousands of albums


def search_artists(query: str) -> List[dict]:
    def load():
        return [{'mbid': a['id'], 'name': a.get('name', ''), 'about': a.get('disambiguation') or a.get('country') or ''}
                for a in _mb('artist', query=query, limit=8).get('artists', [])
                if a.get('score', 0) >= 70 and a['id'] != VARIOUS][:6]
    return _cached('as:' + query.lower(), 3600, load)


def artist(mbid: str) -> dict:
    """An artist and their official releases, newest first; group is the tab an album belongs on."""
    def group(g):
        if g.get('secondary-types'):
            return 'other'  # live, compilation, remix, soundtrack...
        return {'Album': 'album', 'EP': 'ep', 'Single': 'single'}.get(g.get('primary-type'), 'other')

    def load():
        a, out = _mb(f'artist/{mbid}'), []
        for offset in range(0, 500, 100):
            page = _mb('release-group', artist=mbid, inc='artist-credits', limit=100, offset=offset,
                       **{'release-group-status': 'website-default'})  # no bootlegs
            out += [{**_album(g), 'group': group(g), 'released': g.get('first-release-date') or ''}
                    for g in page.get('release-groups', [])]
            if offset + 100 >= page.get('release-group-count', 0):
                break
        life = a.get('life-span') or {}
        years = '–'.join(y for y in ((life.get('begin') or '')[:4], (life.get('end') or '')[:4]) if y)
        about = [a.get('type') or '', (a.get('area') or {}).get('name') or '', years, a.get('disambiguation') or '']
        return {'mbid': mbid, 'name': a.get('name', ''), 'about': ' · '.join(x for x in about if x),
                'albums': sorted(out, key=lambda x: x['released'], reverse=True)}
    return _cached('a:' + mbid, 86400, load)


def _itunes(path: str, what: str = 'topalbums') -> List[dict]:
    entries = _get(f'https://itunes.apple.com/us/rss/{what}/limit={50 if what == "topalbums" else 100}/{path}json')['feed'].get('entry') or []
    out = []
    for e in entries if isinstance(entries, list) else [entries]:
        released = (e.get('im:releaseDate') or {}).get('label', '')  # missing now and then
        a = {'mbid': '', 'artist': e['im:artist']['label'], 'title': e['im:name']['label'], 'kind': 'Album', 'year': released[:4],
             'released': released[:10], 'cover': re.sub(r'/\d+x\d+bb', '/300x300bb', e['im:image'][-1]['label'])}
        if what == 'topsongs':
            a.update(kind='Song', song=True, album=((e.get('im:collection') or {}).get('im:name') or {}).get('label', ''))
        out.append(a)
    return out


def top_singles() -> List[dict]:
    return _listed('singles', 6 * 3600, lambda: _itunes('', 'topsongs'))


def popular_songs() -> List[dict]:
    """The most played songs. This feed names no album; it is often slow, so the first time the singles stand in."""
    def load():
        feed = _get('https://rss.applemarketingtools.com/api/v2/us/music/most-played/100/songs.json')['feed']
        return [{'mbid': '', 'artist': a['artistName'], 'title': a['name'], 'year': (a.get('releaseDate') or '')[:4], 'kind': 'Song', 'song': True,
                 'album': '', 'cover': (a.get('artworkUrl100') or '').replace('100x100', '300x300')} for a in feed['results']]
    return _listed('songs', 6 * 3600, load, quick=lambda: _itunes('', 'topsongs'))


def genre_songs(name: str) -> List[dict]:
    return _listed('gs:' + name, 6 * 3600, lambda: _itunes(f'genre={GENRES[name]}/', 'topsongs'))


def genre(name: str) -> List[dict]:
    return _listed('g:' + name, 6 * 3600, lambda: _itunes(f'genre={GENRES[name]}/'))


def resolve(artist: str, title: str) -> List[dict]:
    """Chart entries carry no MusicBrainz id: find the album."""
    bare = re.sub(r'\s*[\(\[][^)\]]*[\)\]]|\s+-\s+(EP|Single)$', '', title).strip() or title
    q = f'releasegroup:{_quote(bare)} AND artist:{_quote(artist)}'
    return _cached(f'r:{artist}|{title}'.lower(), 86400,
                   lambda: [_album(g) for g in _mb('release-group', query=q, limit=5).get('release-groups', [])])


def by_isrc(isrc: str) -> List[str]:
    """Albums (release group ids) with this recording, studio albums first."""
    return _albums_with(f'isrc:{isrc}') if re.fullmatch(r'[A-Za-z0-9]{12}', isrc) else []


def song_ms(isrc: str) -> int:
    """The recording's length, 0 when unknown."""
    if not re.fullmatch(r'[A-Za-z0-9]{12}', isrc or ''):
        return 0
    def load():  # one code can sit on several recordings (an edit, a typo): the middle one
        lengths = sorted(r['length'] for r in _mb('recording', query=f'isrc:{isrc}', limit=10).get('recordings', []) if r.get('length'))
        return lengths[len(lengths) // 2] if lengths else 0
    return _cached('ms:' + isrc, 86400, load)


def by_song(artist: str, title: str) -> List[str]:
    return _albums_with(f'recording:{_quote(title)} AND artist:{_quote(artist)} AND status:official')


def _albums_with(query: str) -> List[str]:
    def load():
        groups = {}
        for rec in _mb('recording', query=query, limit=5).get('recordings', []):
            for rel in rec.get('releases') or []:
                g = rel.get('release-group') or {}
                if g.get('id') and rel.get('status', 'Official') == 'Official':
                    groups[g['id']] = (bool(g.get('secondary-types')), g.get('primary-type') != 'Album')
        return sorted(groups, key=groups.get)[:3]
    return _cached('w:' + query.lower(), 86400, load)


def charts() -> List[dict]:
    def load():
        feed = _get('https://rss.applemarketingtools.com/api/v2/us/music/most-played/50/albums.json')['feed']
        return [{'mbid': '', 'artist': a['artistName'], 'title': a['name'], 'year': (a.get('releaseDate') or '')[:4],
                 'released': a.get('releaseDate') or '', 'kind': 'Album', 'cover': (a.get('artworkUrl100') or '').replace('100x100', '300x300')}
                for a in feed['results']]
    return _listed('charts', 6 * 3600, load, quick=lambda: _itunes(''))  # this feed is often slow or times out


def new_releases() -> List[dict]:
    """Albums of the last NEW_DAYS days that are on any of the charts, newest first."""
    def load():
        since = time.strftime('%Y-%m-%d', time.gmtime(time.time() - NEW_DAYS * 86400))
        out, failed, sources = {}, 0, [charts] + [partial(genre, g) for g in GENRES]
        with ThreadPoolExecutor(max_workers=6) as pool:
            for done in [pool.submit(source) for source in sources]:
                try:
                    for a in done.result():
                        if a['released'] >= since:
                            out.setdefault((a['artist'].lower(), a['title'].lower()), a)
                except Exception:
                    failed += 1
        if failed == len(sources):
            raise requests.ConnectionError('no chart answered')
        return sorted(out.values(), key=lambda a: a['released'], reverse=True)
    return _listed('new', 6 * 3600, load)


DETAILS_FOR = 30 * 86400  # album details hardly change


def details(mbid: str) -> dict:
    """The album, its track list, and the smallest official edition's track count."""
    def load():
        g = _mb(f'release-group/{mbid}', inc='artist-credits')
        rel = _mb('release', **{'release-group': mbid, 'inc': 'recordings', 'limit': 25}).get('releases', [])
        rel = [r for r in rel if r.get('status') == 'Official'] or rel
        editions = []
        for r in rel:
            tracks = [{'disc': m.get('position', 1), 'n': t.get('position'), 'title': t.get('title', ''),
                       'ms': t.get('length') or 0}
                      for m in r.get('media') or [] if 'DVD' not in (m.get('format') or '') for t in m.get('tracks') or []]
            if tracks:
                editions.append((r.get('date') or '9999', tracks))
        editions.sort(key=lambda e: e[0])
        return {**_album(g), 'tracks': editions[0][1] if editions else [],
                'min_tracks': min((len(t) for _, t in editions), default=0)}
    def kept():  # music.db's copy (30 days), else MusicBrainz
        from music import store
        try:
            hit = store.kept_details(mbid, time.time() - DETAILS_FOR)
        except Exception:
            hit = None
        if hit:
            return hit
        value = load()
        try:
            store.keep_details(mbid, value)
        except Exception as exc:
            logger.debug('keeping the details of %s failed: %s', mbid, exc)
        return value
    return _cached('d:' + mbid, 86400, kept)


def quick_details(mbid: str) -> Optional[dict]:
    """The album's details if they are at hand (memory or music.db), without asking MusicBrainz."""
    with _lock:
        hit = _cache.get('d:' + mbid)
    if hit and hit[0] > time.time():
        return hit[1]
    from music import store
    try:
        return store.kept_details(mbid, time.time() - DETAILS_FOR)
    except Exception:
        return None
