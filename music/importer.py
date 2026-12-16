"""Playlists and Liked Songs exported from Spotify with Exportify (CSV, or the "Export All" zip).

Started by the user. Each album is searched for directly with the artist and album names in the file, two at a
time, and only the wanted songs are linked. MusicBrainz is the backup for songs that were not found that way
(Spotify lists them under a single or a compilation nobody posted). Then the playlist is built in Plex.
"""

import csv
import hashlib
import io
import logging
import os
import re
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List

from music import catalog, jellyfin, match, retry, store, worker

logger = logging.getLogger(__name__)
MAX_FILE = 20 * 1024 * 1024
MAX_FILES = 300
MAX_SONGS = 20000
AT_ONCE = 2  # albums
PAUSE = 1  # seconds after each, to go easy on the indexers
PLAYLIST_EVERY = 180  # seconds between playlist updates while it runs
_running = set()
_lock = threading.Lock()
_backup_lock = threading.Lock()  # two songs can lead to the same MusicBrainz album
_playlist_lock = threading.Lock()


class BadFile(ValueError):
    pass


def _first(names: str, net: bool) -> str:
    """The first artist: exportify.app joins with ", " and escapes commas, exportify.net joins with ";"."""
    return re.split(';' if net else r'(?<!\\),\s', names or '')[0].replace('\\,', ',').strip()


def _all(names: str, net: bool) -> str:
    """Every artist, as "A, B, C" (match.primary_artist takes the first back)."""
    return ', '.join(n.replace('\\,', ',').strip() for n in re.split(';' if net else r'(?<!\\),\s', names or '') if n.strip())


def _int(text: str) -> int:
    return int(text) if text.isdigit() else 0


def _songs(data: bytes, name: str) -> List[dict]:
    rows = csv.DictReader(io.StringIO(data.decode('utf-8-sig', errors='replace')))
    col = {(h or '').strip().lower(): h for h in rows.fieldnames or []}
    if not {'track name', 'album name', 'artist name(s)'} <= set(col):
        raise BadFile(f'{name}: not an Exportify song list (it needs the columns Track Name, Artist Name(s) and Album Name, '
                      'with Exportify set to English).')

    def get(row, key):
        return (row.get(col.get(key, '')) or '').strip()
    net = 'album artist name(s)' not in col  # only exportify.app has it
    out, seen = [], set()
    for row in rows:
        s = {'title': get(row, 'track name'), 'artist': _first(get(row, 'artist name(s)'), net), 'album': get(row, 'album name'),
             'album_artist': _first(get(row, 'album artist name(s)'), net), 'isrc': get(row, 'isrc'),
             'credit': _all(get(row, 'artist name(s)'), net), 'album_credit': _all(get(row, 'album artist name(s)'), net),
             'track': _int(get(row, 'track number')),
             'ms': _int(get(row, 'track duration (ms)') or get(row, 'duration (ms)')), 'disc': _int(get(row, 'disc number')),
             'cover': get(row, 'album image url'),
             'year': (get(row, 'album release date') or get(row, 'release date'))[:4]}
        key = (s['title'].lower(), s['artist'].lower(), s['album'].lower())
        if s['title'] and s['artist'] and key not in seen:
            seen.add(key)
            out.append(s)
    return out[:MAX_SONGS]


def parse(data: bytes, filename: str) -> Dict[str, List[dict]]:
    """{playlist name: songs}"""
    def title(path):
        return re.sub(r'[_\s]+', ' ', os.path.splitext(os.path.basename(path))[0]).strip().title() or 'Playlist'
    if not zipfile.is_zipfile(io.BytesIO(data)):
        out = {title(filename): _songs(data, filename)}
    else:
        out = {}
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            members = [m for m in z.infolist() if m.filename.lower().endswith('.csv')
                       and os.path.basename(m.filename).lower() != 'saved_albums.csv']
            if len(members) > MAX_FILES or sum(m.file_size for m in members) > 5 * MAX_FILE:
                raise BadFile('The zip is too large.')
            for m in members:
                with z.open(m) as f:
                    body = f.read(MAX_FILE + 1)
                if len(body) > MAX_FILE:
                    raise BadFile(f'{m.filename} is too large.')
                out[title(m.filename)] = _songs(body, m.filename)
    out = {k: v for k, v in out.items() if v}
    if not out:
        raise BadFile('No songs found in that file.')
    return out


def start(iid: int) -> None:
    with _lock:
        if iid in _running:
            return
        _running.add(iid)
    threading.Thread(target=_run, args=(iid,), daemon=True, name=f'music-import-{iid}').start()


def request_song(song: dict) -> None:
    """Fetch one song, the way an import does."""
    iid = store.add_request(song)
    logger.info('requested song: %s - %s', song['artist'], song['title'])
    start(iid)


def resume() -> None:
    for i in store.imports():
        if i['state'] in ('matching', 'fetching'):
            start(i['id'])


def _state(iid: int) -> str:
    return (store.get_import(iid) or {}).get('state', '')


def _run(iid: int) -> None:
    try:
        if _state(iid) == 'matching':  # an import of the old kind: what it has not looked up is searched directly
            store.set_songs(iid, [s['pos'] for s in store.import_songs(iid, 'new')], 'matched')
            store.set_import(iid, state='matched', error='')
        if _state(iid) == 'fetching':
            _fetch(iid)
    except Exception as exc:
        logger.exception('import %s stopped', iid)
        if _state(iid):
            store.set_import(iid, state='paused', error=f'Stopped: {type(exc).__name__}. Press Continue to go on.')
    finally:
        with _lock:
            _running.discard(iid)
        i = store.get_import(iid)
        if i and i.get('kind') == 'requests' and i['state'] == 'done' and i['counts'].get('matched'):
            store.set_import(iid, state='fetching')  # asked for while the last one finished
            start(iid)


def _find_album(s: dict) -> tuple:
    """(mbid, the song's title there), or ('', '')."""
    for artist in dict.fromkeys([s['album_artist'] or s['artist'], s['artist']]):
        for a in catalog.resolve(artist, s['album'])[:3] if s['album'] else []:
            if match.bare(a['title']) != match.bare(s['album']):
                continue
            song = match.song_on(catalog.details(a['mbid'])['tracks'], s['title'])
            if song:
                return a['mbid'], song
    for find in (lambda: catalog.by_isrc(s['isrc']), lambda: catalog.by_song(s['artist'], match.plain(s['title']))):
        for mbid in find():
            song = match.song_on(catalog.details(mbid)['tracks'], s['title'])
            if song:
                return mbid, song
    return '', ''


def _album_id(artist: str, album: str) -> str:
    """The id of this album in the library, else one made from its name."""
    mine = worker.same_album(artist, album)
    if mine:
        return mine['mbid']
    name = (match.normalize(artist), match.normalize(match.plain(album)))
    return worker.DIRECT + hashlib.sha1(repr(name).encode()).hexdigest()[:20]


def _direct(songs: List[dict]) -> Dict[int, tuple]:
    """Search for the album as Spotify names it. {pos: (album id, title there)} of the songs it gave."""
    s = songs[0]
    artist = s['album_artist'] or s['artist']
    if not s['album'] or artist.lower() == 'various artists':
        return {}
    aid = _album_id(artist, s['album'])
    if not aid.startswith(worker.DIRECT):  # already here from Discover, with its track list
        titles = {x['pos']: match.song_on((store.get(aid) or {}).get('tracks') or [], x['title']) for x in songs}
        have = _add(aid, [t for t in titles.values() if t]) if any(titles.values()) else set()
        return {p: (aid, t) for p, t in titles.items() if t in have}
    tracks = [{'title': x['title'], 'n': x['track'], 'disc': x['disc'], 'artist': x['artist'], 'ms': _ms(x)} for x in songs]
    mine = store.get(aid)
    if not mine:
        store.add(aid, artist=artist, title=s['album'], year=s['year'] or '', cover=s['cover'] or '',
                  only=[t['title'] for t in tracks], credit=s.get('album_credit') or '')
        store.update(aid, tracks=tracks)
        worker.fetch_now(aid)
    else:
        known = {t['title'] for t in mine['tracks']}
        store.update(aid, tracks=mine['tracks'] + [t for t in tracks if t['title'] not in known])
    have = _add(aid, [t['title'] for t in tracks]) if mine else _in_library(aid)
    if not have and (store.get(aid) or {}).get('state') == store.FAILED:
        store.delete(aid)  # nothing was linked; the backup makes its own entry
    return {x['pos']: (aid, x['title']) for x in songs if x['title'] in have}


def _ms(s: dict) -> int:
    """The song's length, looked up by its ISRC when the import did not keep it. It tells versions apart."""
    if s.get('ms'):
        return s['ms']
    try:
        return catalog.song_ms(s['isrc'] or '')
    except Exception:
        return 0


def _single(s: dict) -> tuple:
    """(album id, title) of the song as a release of its own, ('', '') when there is none."""
    title = match.plain(s['title'])
    if match.normalize(title) == match.normalize(match.plain(s['album'] or '')):
        return '', ''  # that was the album search
    return _direct([{**s, 'album': title, 'album_artist': s['artist'], 'album_credit': s.get('credit') or '', 'track': 0}]
                   ).get(s['pos'], ('', ''))


def _year(s: dict) -> str:
    """The song's year; an ISRC carries it (USUG11801651: 2018)."""
    isrc = s.get('isrc') or ''
    if len(isrc) == 12 and isrc[5:7].isdigit():
        yy = int(isrc[5:7])
        return str(2000 + yy if yy <= int(time.strftime('%y')) else 1900 + yy)
    return s.get('year') or ''


def _song_album(s: dict) -> tuple:
    """(album id, title) of the entry for a song on its own, new (an old one is replaced) unless the song is in."""
    title, artist = match.plain(s['title']), s['artist']
    aid = worker.DIRECT + hashlib.sha1(repr(('pack', match.normalize(artist), match.normalize(title))).encode()).hexdigest()[:20]
    if title in _in_library(aid):
        return aid, title
    store.delete(aid)
    store.add(aid, artist=artist, title=title, year=s['year'] or '', cover=s['cover'] or '', kind='Song', only=[title],
              credit=s.get('credit') or '')
    store.update(aid, tracks=[{'title': title, 'n': 0, 'disc': 0, 'artist': artist, 'ms': _ms(s)}], state=store.WORKING)
    return aid, title


def _from_packs(s: dict) -> tuple:
    """(album id, title) of the song taken out of a discography, another album or a chart pack."""
    aid, title = _song_album(s)
    if (store.get(aid) or {}).get('state') == store.READY or worker.fetch_from_packs(aid, s['artist'], title, _year(s)):
        return aid, title
    store.delete(aid)
    return '', ''


def _album_version(s: dict, base: str) -> tuple:
    """The song's album version when its edit ("- Radio Edit", "- Single Version") is nowhere: the same searches with
    the plain title. Its length is not known, so none is checked; live, remixed and re-recorded files never match."""
    plain = {**s, 'title': base, 'ms': 0, 'isrc': ''}
    got = _direct([plain]).get(s['pos']) or _single(plain)
    if not (got and got[0]):
        got = _from_packs(plain)
    if got and got[0]:
        logger.info('%s - %s: not found as such, the album version %s is in', s['artist'], s['title'], base)
    return got if got and got[0] else ('', '')


def _download(s: dict) -> bool:
    """No one has the song cached: Real-Debrid downloads it on its servers (opt-in), and when that finds nothing,
    qBittorrent on this machine (opt-in; Local downloads -> Order can put it before Real-Debrid downloads).
    worker.check_downloads finishes both; a failed Real-Debrid download hands the song to qBittorrent."""
    from music import local
    if local.can_download() and (local.order() != 'last' or not worker.can_download()):
        aid, _ = _song_album(s)
        local.queue(aid, s['import_id'], s['pos'])
        store.set_songs(s['import_id'], [s['pos']], 'downloading')
        logger.info('%s - %s: queued for qBittorrent', s['artist'], s['title'])
        return True
    if not worker.can_download():
        return False
    aid, _ = _song_album(s)
    store.update(aid, state=store.DOWNLOADING, error='Waiting for a free download slot.')
    store.add_download(aid, s['import_id'], s['pos'])
    store.set_songs(s['import_id'], [s['pos']], 'downloading')
    logger.info('%s - %s: not cached anywhere, queued for downloading', s['artist'], s['title'])
    return True


def _searched(s: dict, mbid: str) -> bool:
    """Whether this album is what _direct or _single already searched for (and it is not here)."""
    if store.get(mbid):
        return False
    info = catalog.details(mbid)

    def name(artist, title):
        return match.normalize(artist), match.normalize(match.plain(title or ''))
    return name(info['artist'], info['title']) in [name(s['album_artist'] or s['artist'], s['album']), name(s['artist'], s['title'])]


def _in_library(mbid: str) -> set:
    mine = store.get(mbid)
    return {t for t, _ in mine['songs']} if mine and mine['state'] == store.READY else set()


def _get_album(iid: int, songs: List[dict]) -> None:
    try:
        _get_songs(iid, songs)
    except Exception:
        logger.exception('%s - %s failed', songs[0]['artist'], songs[0]['album'])
        left = {s['pos'] for s in store.import_songs(iid, 'matched')}
        retry.fail_songs(iid, [s['pos'] for s in songs if s['pos'] in left])


def _get_songs(iid: int, songs: List[dict]) -> None:
    if _state(iid) != 'fetching':
        return  # paused or removed
    from music import local
    why = worker.unavailable_for_local() if local.first() else worker.unavailable() or (
        'Your indexers have reached their daily limit. Press Continue tomorrow.' if worker.out_of_quota() else '')
    if why:
        logger.info('import paused: %s', why)
        return store.set_import(iid, state='paused', error=why)
    # Matched before (an older import, or a retry): the backup then needs no new lookup, unless it was another recording.
    known = [s for s in songs if s['mbid'] and s['song'] and not s['mbid'].startswith(worker.DIRECT)
             and match.normalize(match.plain(s['song'])) == match.normalize(match.plain(s['title']))]
    got = {} if local.first() else _direct(songs)
    for pos, found in got.items():  # before the backup runs: it can give the album its MusicBrainz id
        store.set_songs(iid, [pos], 'ready', *found)
    for s in songs:
        if s['pos'] in got:
            continue
        if _state(iid) != 'fetching':
            return
        if local.first():  # Local downloads -> Order "first": no cached sources, straight to qBittorrent
            _download(s)
            continue
        mbid, song = _single(s)
        if mbid:
            store.set_songs(iid, [s['pos']], 'ready', mbid, song)
            continue
        mbid, song = s['mbid'], s['song']
        with _backup_lock:
            try:
                if s not in known:
                    mbid, song = _find_album(s)
                    logger.info('%s - %s: %s', s['artist'], s['title'], 'found by MusicBrainz' if mbid else 'not found')
                if mbid:
                    worker.adopt(mbid, catalog.details(mbid), wait=900)
                # The same names were just searched for: MusicBrainz only helps when it knows the song from elsewhere.
                ok = bool(mbid) and not _searched(s, mbid) and song in _add(mbid, [song])
            except Exception as exc:  # MusicBrainz is down: the song can be retried
                logger.warning('MusicBrainz lookup of %s - %s failed (%s)', s['artist'], s['title'], type(exc).__name__)
                ok = False
        if not ok:
            mbid, song = _from_packs(s)
            ok = bool(mbid)
        if not ok and (base := match.edit_base(s['title'])):
            mbid, song = _album_version(s, base)
            ok = bool(mbid)
        if ok:
            store.set_songs(iid, [s['pos']], 'ready', mbid, song)
        elif not _download(s):
            retry.fail_songs(iid, [s['pos']])  # sleeps, then is blacklisted, like a film or show
    time.sleep(PAUSE)


def _fetch(iid: int) -> None:
    updated = time.time()
    # Again while songs are left: Pause and a quick Continue skips the albums in between.
    while _state(iid) == 'fetching' and (left := store.import_songs(iid, 'matched')):
        albums: Dict[tuple, List[dict]] = {}
        for s in left:
            key = ((s['album_artist'] or s['artist']).lower(), match.plain(s['album'] or s['title']).lower())
            albums.setdefault(key, []).append(s)
        with ThreadPoolExecutor(max_workers=AT_ONCE, thread_name_prefix='music-import') as pool:
            for done in [pool.submit(_get_album, iid, songs) for songs in albums.values()]:
                done.result()
                if time.time() - updated > PLAYLIST_EVERY and _state(iid) == 'fetching':
                    build_playlist(iid)
                    updated = time.time()
    if _state(iid) != 'fetching':
        return
    store.set_import(iid, state='done', error='')
    if (store.get_import(iid) or {}).get('kind') == 'requests':
        return
    for _ in range(6):  # Plex needs a moment to scan the last album
        time.sleep(20)
        if build_playlist(iid):
            return


def _add(mbid: str, titles: List[str]) -> set:
    """Get these songs of an album; returns the titles that are in the library."""
    mine = store.get(mbid)
    if not mine:
        info = catalog.details(mbid)
        store.add(mbid, only=titles, **{k: info[k] for k in ('artist', 'title', 'year', 'kind', 'cover')})
        worker.fetch_now(mbid)
    elif mine['state'] == store.FAILED:
        store.update(mbid, only=list(dict.fromkeys(mine['only'] + titles)) if mine['only'] else [],
                     before=mine['only'], state=store.WANTED, error='', tried=[])
        worker.fetch_now(mbid)
    elif mine['only'] and set(titles) - set(mine['only']):
        store.update(mbid, only=list(dict.fromkeys(mine['only'] + titles)), before=mine['only'], state=store.WANTED, error='',
                     tried=[])
        worker.fetch_now(mbid)
    deadline = time.time() + 1800
    while (mine := store.get(mbid)) and mine['state'] in (store.WANTED, store.WORKING) and time.time() < deadline:
        time.sleep(3)  # the user asked for it at the same time
    if mine and mine['state'] == store.FAILED and not mine['files']:
        store.delete(mbid)  # the import's list has the missing songs; no failed albums in the library
    return _in_library(mbid)


def build_playlist(iid: int) -> bool:
    """Create or refresh the playlist on Plex and Jellyfin. True when every song in the library is on it."""
    with _playlist_lock:
        return _build_playlist(iid)


def _build_playlist(iid: int) -> bool:
    i, want = store.get_import(iid), []
    if not i or i.get('kind') == 'requests':
        return True
    for s in store.import_songs(iid, 'ready'):
        path = dict((store.get(s['mbid']) or {}).get('songs') or []).get(s['song'])
        if path:
            want.append(path)
    if not want:
        return True
    done = _plex_playlist(iid, i, want) if worker.plex_configured() else True
    if jellyfin.enabled():
        try:
            key, complete = jellyfin.playlist(i['name'], want, i.get('jellyfin_key') or '', worker.settings()['library_path'])
            if key != (i.get('jellyfin_key') or ''):
                store.set_import(iid, jellyfin_key=key)
            done = done and complete
        except Exception as exc:
            logger.warning('Jellyfin playlist %s failed: %s', i['name'], type(exc).__name__)
            done = False
    return done


def _plex_playlist(iid: int, i: dict, want: List[str]) -> bool:
    try:
        plex, tracks = worker.plex_tracks(worker.settings()['library_path'])
        by_file = {p.file: t for t in tracks for m in t.media for p in m.parts}
        items = [by_file[p] for p in want if p in by_file]
        if not items:
            return False
        old = None
        if i['plex_key']:  # only ever the playlist this import made
            old = next((p for p in plex.playlists() if str(p.ratingKey) == i['plex_key']), None)
        if old:
            have = {t.ratingKey for t in old.items()}
            new = [t for t in items if t.ratingKey not in have]
            if new:
                old.addItems(new)
        else:
            store.set_import(iid, plex_key=str(plex.createPlaylist(i['name'], items=items).ratingKey))
        logger.info('Plex playlist %s: %d of %d songs', i['name'], len(items), len(want))
        return len(items) == len(want)
    except Exception as exc:
        logger.warning('Plex playlist %s failed: %s', i['name'], type(exc).__name__)
        return False
