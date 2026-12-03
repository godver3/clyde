"""Playlists and Liked Songs exported from Spotify with Exportify (CSV, or the "Export All" zip).

1. match every song to an album on MusicBrainz (nothing is fetched);
2. the user starts it: albums are fetched one after the other, only the wanted songs are linked;
3. the playlist is built in Plex.
"""

import csv
import io
import logging
import os
import re
import threading
import time
import zipfile
from typing import Dict, List

from music import catalog, match, store, worker

logger = logging.getLogger(__name__)
MAX_FILE = 20 * 1024 * 1024
MAX_FILES = 300
MAX_SONGS = 20000
PAUSE = 5  # seconds between albums, to go easy on the indexers
_running = set()
_lock = threading.Lock()


class BadFile(ValueError):
    pass


def _first(names: str, net: bool) -> str:
    """The first artist: exportify.app joins with ", " and escapes commas, exportify.net joins with ";"."""
    return re.split(';' if net else r'(?<!\\),\s', names or '')[0].replace('\\,', ',').strip()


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
             'album_artist': _first(get(row, 'album artist name(s)'), net), 'isrc': get(row, 'isrc')}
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


def resume() -> None:
    for i in store.imports():
        if i['state'] in ('matching', 'fetching'):
            start(i['id'])


def _state(iid: int) -> str:
    return (store.get_import(iid) or {}).get('state', '')


def _run(iid: int) -> None:
    try:
        if _state(iid) == 'matching':
            _match(iid)
        if _state(iid) == 'fetching':
            _fetch(iid)
    except Exception as exc:
        logger.exception('import %s stopped', iid)
        if _state(iid):
            store.set_import(iid, state='paused', error=f'Stopped: {type(exc).__name__}. Press Continue to go on.')
    finally:
        with _lock:
            _running.discard(iid)


def _find_album(s: dict) -> tuple:
    """(mbid, the song's title there), or ('', '')."""
    for artist in dict.fromkeys([s['album_artist'] or s['artist'], s['artist']]):
        for a in catalog.resolve(artist, s['album'])[:3] if s['album'] else []:
            if match.bare(a['title']) != match.bare(s['album']):
                continue
            song = match.song_on(catalog.details(a['mbid'])['tracks'], s['title'])
            if song:
                return a['mbid'], song
    for mbid in catalog.by_isrc(s['isrc']) if s['isrc'] else []:
        song = match.song_on(catalog.details(mbid)['tracks'], s['title'])
        if song:
            return mbid, song
    return '', ''


def _match(iid: int) -> None:
    failures = 0
    for s in store.import_songs(iid, 'new'):
        if _state(iid) != 'matching':
            return  # removed
        try:
            mbid, song = _find_album(s)
            failures = 0
        except Exception as exc:  # MusicBrainz is down: not the song's fault
            failures += 1
            logger.warning('MusicBrainz lookup of %s - %s failed (%s)', s['artist'], s['title'], type(exc).__name__)
            if failures >= 5:
                raise
            time.sleep(20)
            continue  # stays "new"; looked up again on Continue
        store.set_songs(iid, [s['pos']], 'matched' if mbid else 'nomatch', mbid or None, song or None)
        if not mbid:
            logger.info('no album found for %s - %s (%s)', s['artist'], s['title'], s['album'])
    i = store.get_import(iid)
    logger.info('import %s: %s', i['name'], i['counts'])
    store.set_import(iid, state='matched', error='')


def _fetch(iid: int) -> None:
    albums: Dict[str, List[dict]] = {}
    for s in store.import_songs(iid, 'matched'):
        albums.setdefault(s['mbid'], []).append(s)
    for mbid, songs in albums.items():
        if _state(iid) != 'fetching':
            return  # paused or removed
        why = worker.unavailable() or ('Your indexers have reached their daily limit. Press Continue tomorrow.'
                                       if worker.out_of_quota() else '')
        if why:
            logger.info('import paused: %s', why)
            return store.set_import(iid, state='paused', error=why)
        have = _add(mbid, list(dict.fromkeys(s['song'] for s in songs)))
        store.set_songs(iid, [s['pos'] for s in songs if s['song'] in have], 'ready')
        store.set_songs(iid, [s['pos'] for s in songs if s['song'] not in have], 'failed')
        time.sleep(PAUSE)
    store.set_import(iid, state='done', error='')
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
    return {t for t, _ in mine['songs']} if mine and mine['state'] == store.READY else set()


def build_playlist(iid: int) -> bool:
    """Create or refresh the playlist in Plex. True when every song in the library is on it."""
    i, want = store.get_import(iid), []
    if not i:
        return True
    for s in store.import_songs(iid, 'ready'):
        path = dict((store.get(s['mbid']) or {}).get('songs') or []).get(s['song'])
        if path:
            want.append(path)
    if not want:
        return True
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
