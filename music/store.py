"""music.db: the requested albums."""

import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from typing import List, Optional

WANTED, WORKING, READY, FAILED = 'wanted', 'working', 'ready', 'failed'
DOWNLOADING = 'downloading'  # a song no one had cached: the debrid account is downloading it (see worker.check_downloads)
_JSON = ('tracks', 'files', 'tried', 'only', 'before', 'songs')  # only: song titles to link ([] = the whole album);
# before: what `only` was, to go back to when an addition can't be had; songs: [title, link] pairs
_FIELDS = frozenset({'artist', 'credit', 'title', 'year', 'kind', 'cover', 'state', 'error', 'job_id', 'release_name', 'folder',
                     'quality', *_JSON, *('wakes', 'next_try', 'blacklisted')})
# A failed album or import song sleeps and is searched again like a film or show (music/retry.py): wakes so far, when the
# next search is (0: none), when it was blacklisted (0: it was not).
_RETRY_COLUMNS = (('wakes', 'INTEGER DEFAULT 0'), ('next_try', 'REAL DEFAULT 0'), ('blacklisted', 'REAL DEFAULT 0'))


def _path() -> str:
    return os.path.join(os.environ.get('USER_DB_CONTENT', '/user/db_content'), 'music.db')


_schema_lock = threading.Lock()
_schema_done: set = set()  # music.db paths whose tables and columns are up to date in this process


def _connect() -> sqlite3.Connection:
    path = _path()
    fresh = path not in _schema_done or not os.path.exists(path)  # a deleted music.db is made again
    conn = sqlite3.connect(path, timeout=20)
    conn.row_factory = sqlite3.Row
    if fresh:
        # One thread at a time (it is idempotent then): two threads that both found a column missing both added it,
        # and one failed with "duplicate column".
        with _schema_lock:
            _schema(conn)
            _schema_done.add(path)
    return conn


def _schema(conn: sqlite3.Connection) -> None:
    conn.execute('''CREATE TABLE IF NOT EXISTS albums (
        mbid TEXT PRIMARY KEY, artist TEXT NOT NULL, title TEXT NOT NULL, year TEXT, kind TEXT, cover TEXT,
        state TEXT NOT NULL, error TEXT, job_id TEXT, release_name TEXT, folder TEXT, quality TEXT,
        tracks TEXT, files TEXT, tried TEXT, only TEXT, before TEXT, added_at REAL, updated_at REAL)''')
    album_cols = {r['name'] for r in conn.execute('PRAGMA table_info(albums)')}
    if 'songs' not in album_cols:
        conn.execute('ALTER TABLE albums ADD COLUMN songs TEXT')
    if 'credit' not in album_cols:  # every artist of the song or album ("Marshmello, Khalid"); artist is the first
        conn.execute("ALTER TABLE albums ADD COLUMN credit TEXT DEFAULT ''")
    for name, kind in _RETRY_COLUMNS:
        if name not in album_cols:
            conn.execute(f'ALTER TABLE albums ADD COLUMN {name} {kind}')
    conn.execute('CREATE TABLE IF NOT EXISTS seerr_requests (source TEXT, request_id TEXT, PRIMARY KEY (source, request_id))')
    conn.execute('CREATE TABLE IF NOT EXISTS listings (hash TEXT PRIMARY KEY, paths TEXT)')
    # MusicBrainz album details (catalog.details), kept over restarts: each one costs two slow MusicBrainz calls.
    conn.execute('CREATE TABLE IF NOT EXISTS details (mbid TEXT PRIMARY KEY, at REAL, data TEXT)')  # audio files of torrents looked into
    # Not wanted: releases the mount failed for good (articles gone, encrypted, no audio). Never tried again.
    conn.execute('CREATE TABLE IF NOT EXISTS dead_releases (key TEXT PRIMARY KEY, name TEXT, why TEXT, at REAL)')
    # Releases (or release + song) to leave out until a time: not cached, the song is not in it... Kept over restarts and retries.
    conn.execute('CREATE TABLE IF NOT EXISTS skips (key TEXT PRIMARY KEY, until REAL)')
    # Search results, so a retry does not spend indexer API hits on a search made a moment ago.
    conn.execute('CREATE TABLE IF NOT EXISTS searches (query TEXT PRIMARY KEY, at REAL, results TEXT)')
    # Songs the debrid account downloads; started: when the torrent was added (0: waits for a free slot). The import song to
    # mark ready when it is in.
    conn.execute('CREATE TABLE IF NOT EXISTS downloads (mbid TEXT PRIMARY KEY, import_id INTEGER, pos INTEGER, started REAL)')
    # via: 'local' (qBittorrent on this machine, music/local.py); 'rd' only in rows from the removed Real-Debrid downloads. The
    # torrent's hash, the release key, whether its files were chosen, progress (0-1) and when it last moved. An album
    # request has no import_id / pos.
    have = {r['name'] for r in conn.execute('PRAGMA table_info(downloads)')}
    for name, kind in (('via', "TEXT DEFAULT 'rd'"), ('hash', "TEXT DEFAULT ''"), ('release_key', "TEXT DEFAULT ''"),
                       ('selected', 'INTEGER DEFAULT 0'), ('progress', 'REAL DEFAULT 0'), ('moved_at', 'REAL DEFAULT 0'),
                       ('pick', "TEXT DEFAULT ''"),  # a release picked by hand (JSON): the only one tried
                       ('slsk', "TEXT DEFAULT ''")):  # the Soulseek user and files being downloaded (JSON, music/slsk.py)
        if name not in have:
            conn.execute(f'ALTER TABLE downloads ADD COLUMN {name} {kind}')
    conn.execute('''CREATE TABLE IF NOT EXISTS imports (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL, state TEXT NOT NULL, error TEXT, plex_key TEXT, added_at REAL)''')
    if 'kind' not in {r['name'] for r in conn.execute('PRAGMA table_info(imports)')}:
        conn.execute("ALTER TABLE imports ADD COLUMN kind TEXT DEFAULT ''")  # 'requests': single songs, no playlist
    if 'jellyfin_key' not in {r['name'] for r in conn.execute('PRAGMA table_info(imports)')}:
        conn.execute('ALTER TABLE imports ADD COLUMN jellyfin_key TEXT')
    conn.execute('''CREATE TABLE IF NOT EXISTS import_songs (
        import_id INTEGER NOT NULL, pos INTEGER NOT NULL, title TEXT, artist TEXT, album TEXT, album_artist TEXT, isrc TEXT,
        mbid TEXT, song TEXT, state TEXT NOT NULL, track INTEGER, disc INTEGER, cover TEXT, year TEXT, ms INTEGER,
        PRIMARY KEY (import_id, pos))''')
    have = {r['name'] for r in conn.execute('PRAGMA table_info(import_songs)')}
    for name, kind in (('track', 'INTEGER'), ('disc', 'INTEGER'), ('cover', 'TEXT'), ('year', 'TEXT'), ('ms', 'INTEGER'),
                       ('credit', 'TEXT'), ('album_credit', 'TEXT'), *_RETRY_COLUMNS):
        if name not in have:
            conn.execute(f'ALTER TABLE import_songs ADD COLUMN {name} {kind}')


def _row(r) -> dict:
    d = dict(r)
    for k in _JSON:
        d[k] = json.loads(d[k] or '[]')
    return d


def add(mbid: str, **f) -> bool:
    """False when the album is already there."""
    now = time.time()
    with closing(_connect()) as c, c:
        return c.execute(
            'INSERT OR IGNORE INTO albums (mbid, artist, title, year, kind, cover, state, only, added_at, updated_at, credit) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?)',
            (mbid, f['artist'], f['title'], f.get('year', ''), f.get('kind', ''), f.get('cover', ''), WANTED,
             json.dumps(f.get('only') or []), now, now, f.get('credit') or '')
        ).rowcount > 0


def update(mbid: str, **f) -> None:
    unknown = set(f) - _FIELDS
    if unknown:
        raise ValueError(f'unknown fields: {unknown}')
    cols = ', '.join(f'{k}=?' for k in f)
    vals = [json.dumps(v) if k in _JSON else v for k, v in f.items()]
    with closing(_connect()) as c, c:
        c.execute(f'UPDATE albums SET {cols}, updated_at=? WHERE mbid=?', (*vals, time.time(), mbid))


def get(mbid: str) -> Optional[dict]:
    with closing(_connect()) as c:
        r = c.execute('SELECT * FROM albums WHERE mbid=?', (mbid,)).fetchone()
    return _row(r) if r else None


def all_albums() -> List[dict]:
    with closing(_connect()) as c:
        return [_row(r) for r in c.execute('SELECT * FROM albums ORDER BY added_at DESC')]


def rekey(old: str, new: str, titles: dict, **f) -> None:
    """Give an album another id; titles: {old song title: new one}."""
    with closing(_connect()) as c, c:
        c.execute('UPDATE albums SET mbid=? WHERE mbid=?', (new, old))
        for a, b in titles.items():
            c.execute('UPDATE import_songs SET song=? WHERE mbid=? AND song=?', (b, old, a))
        c.execute('UPDATE import_songs SET mbid=? WHERE mbid=?', (new, old))
    update(new, **f)


def has_job(job_id: str) -> bool:
    with closing(_connect()) as c:
        return c.execute('SELECT 1 FROM albums WHERE job_id=?', (job_id,)).fetchone() is not None


def listing(info_hash: str) -> Optional[List[str]]:
    with closing(_connect()) as c:
        r = c.execute('SELECT paths FROM listings WHERE hash=?', (info_hash,)).fetchone()
    return json.loads(r['paths']) if r else None


def keep_listing(info_hash: str, paths: List[str]) -> None:
    with closing(_connect()) as c, c:
        c.execute('INSERT OR REPLACE INTO listings VALUES (?, ?)', (info_hash, json.dumps(paths)))


def kept_details(mbid: str, since: float) -> Optional[dict]:
    if not os.path.exists(_path()):
        return None  # no music.db: music is not used, and none is made for a lookup
    with closing(_connect()) as c:
        r = c.execute('SELECT data FROM details WHERE mbid=? AND at>=?', (mbid, since)).fetchone()
    return json.loads(r['data']) if r else None


def keep_details(mbid: str, data: dict) -> None:
    with closing(_connect()) as c, c:
        c.execute('INSERT OR REPLACE INTO details VALUES (?, ?, ?)', (mbid, time.time(), json.dumps(data)))


def mark_dead(key: str, name: str, why: str) -> None:
    with closing(_connect()) as conn, conn:
        conn.execute('INSERT OR REPLACE INTO dead_releases VALUES (?, ?, ?, ?)', (key, name, (why or '')[:500], time.time()))


def dead(keys: List[str]) -> set:
    """The ones of these release keys that are not wanted."""
    keys = list(dict.fromkeys(keys))
    if not keys:
        return set()
    with closing(_connect()) as conn:
        return {r[0] for r in conn.execute(
            f"SELECT key FROM dead_releases WHERE key IN ({','.join('?' * len(keys))})", keys)}


def set_skip(key: str, until: float) -> None:
    with closing(_connect()) as conn, conn:
        conn.execute('INSERT INTO skips VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET until=MAX(until, excluded.until)', (key, until))


def skipped(keys: List[str], now: float) -> set:
    keys = list(dict.fromkeys(keys))
    if not keys:
        return set()
    with closing(_connect()) as conn:
        return {r[0] for r in conn.execute(
            f"SELECT key FROM skips WHERE until > ? AND key IN ({','.join('?' * len(keys))})", [now, *keys])}


def clear_skips() -> None:
    with closing(_connect()) as conn, conn:
        conn.execute('DELETE FROM skips')


def cached_search(query: str, newer_than: float) -> Optional[List[dict]]:
    with closing(_connect()) as conn:
        r = conn.execute('SELECT results FROM searches WHERE query=? AND at > ?', (query, newer_than)).fetchone()
    return json.loads(r['results']) if r else None


def keep_search(query: str, results: List[dict]) -> None:
    with closing(_connect()) as conn, conn:
        conn.execute('DELETE FROM searches WHERE at < ?', (time.time() - 7 * 86400,))
        conn.execute('INSERT OR REPLACE INTO searches VALUES (?, ?, ?)', (query, time.time(), json.dumps(results)))


def request_seen(source: str, request_id) -> bool:
    with closing(_connect()) as c:
        return c.execute('SELECT 1 FROM seerr_requests WHERE source=? AND request_id=?', (source, str(request_id))).fetchone() is not None


def mark_request(source: str, request_id) -> None:
    with closing(_connect()) as c, c:
        c.execute('INSERT OR IGNORE INTO seerr_requests VALUES (?, ?)', (source, str(request_id)))


def delete(mbid: str) -> None:
    with closing(_connect()) as c, c:
        c.execute('DELETE FROM albums WHERE mbid=?', (mbid,))
        c.execute("UPDATE import_songs SET state='failed' WHERE state='downloading' AND (import_id, pos) IN "
                  "(SELECT import_id, pos FROM downloads WHERE mbid=?)", (mbid,))  # removed while downloading
        c.execute('DELETE FROM downloads WHERE mbid=?', (mbid,))


def add_download(mbid: str, iid: Optional[int], pos: Optional[int], via: str = 'local') -> None:
    with closing(_connect()) as c, c:
        c.execute('INSERT OR REPLACE INTO downloads (mbid, import_id, pos, started, via) VALUES (?, ?, ?, 0, ?)',
                  (mbid, iid, pos, via))


_DOWNLOAD_FIELDS = frozenset({'started', 'hash', 'release_key', 'selected', 'progress', 'moved_at', 'pick', 'slsk'})


def update_download(mbid: str, **f) -> None:
    if set(f) - _DOWNLOAD_FIELDS:
        raise ValueError(f'unknown fields: {set(f) - _DOWNLOAD_FIELDS}')
    with closing(_connect()) as c, c:
        c.execute(f"UPDATE downloads SET {', '.join(k + '=?' for k in f)} WHERE mbid=?", (*f.values(), mbid))


def downloads() -> List[dict]:
    with closing(_connect()) as c:
        return [dict(r) for r in c.execute('SELECT * FROM downloads ORDER BY rowid')]


def drop_download(mbid: str) -> None:
    with closing(_connect()) as c, c:
        c.execute('DELETE FROM downloads WHERE mbid=?', (mbid,))


def set_download(mbid: str, started: float) -> None:
    with closing(_connect()) as c, c:
        c.execute('UPDATE downloads SET started=? WHERE mbid=?', (started, mbid))


# ---- imported playlists (Exportify) -------------------------------------------
# import: matched (waits for the user) -> fetching -> done; or paused. Older ones can still be "matching".
# song: matched -> ready | failed | downloading (-> ready | failed). mbid: the album it was found on.

def add_import(name: str, songs: List[dict]) -> int:
    with closing(_connect()) as c, c:
        iid = c.execute("INSERT INTO imports (name, state, added_at) VALUES (?, 'matched', ?)", (name, time.time())).lastrowid
        c.executemany("INSERT INTO import_songs (import_id, pos, title, artist, album, album_artist, isrc, track, disc, "
                      "cover, year, ms, credit, album_credit, state) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'matched')",
                      [(iid, n, s['title'], s['artist'], s['album'], s['album_artist'], s['isrc'],
                        s.get('track'), s.get('disc'), s.get('cover'), s.get('year'), s.get('ms'), s.get('credit') or '',
                        s.get('album_credit') or '') for n, s in enumerate(songs)])
    return iid


def add_request(song: dict) -> int:
    """Put a song on the list of single requests; returns the list's id."""
    with closing(_connect()) as c, c:
        c.execute('BEGIN IMMEDIATE')
        row = c.execute("SELECT id FROM imports WHERE kind='requests'").fetchone()
        iid = row['id'] if row else c.execute(
            "INSERT INTO imports (name, state, added_at, kind) VALUES ('Requested songs', 'done', ?, 'requests')", (time.time(),)).lastrowid
        same = c.execute('SELECT pos FROM import_songs WHERE import_id=? AND lower(artist)=lower(?) AND lower(title)=lower(?)',
                         (iid, song['artist'], song['title'])).fetchone()
        if same:
            # Asked for again by hand: a new start, no wakes used (music/retry.py)
            c.execute("UPDATE import_songs SET state='matched', wakes=0, next_try=0, blacklisted=0 WHERE import_id=? AND pos=?",
                      (iid, same['pos']))
        else:
            c.execute("INSERT INTO import_songs (import_id, pos, title, artist, album, album_artist, isrc, cover, year, state) SELECT ?, "
                      "COALESCE(MAX(pos), -1) + 1, ?, ?, ?, '', '', ?, ?, 'matched' FROM import_songs WHERE import_id=?",
                      (iid, song['title'], song['artist'], song.get('album') or '', song.get('cover') or '', song.get('year') or '', iid))
        c.execute("UPDATE imports SET state='fetching', error='' WHERE id=?", (iid,))
    return iid


def requested() -> List[list]:
    with closing(_connect()) as c:
        return [list(r) for r in c.execute("SELECT s.artist, s.title, s.state FROM import_songs s JOIN imports i ON i.id = s.import_id WHERE i.kind='requests'")]


def imports() -> List[dict]:
    with closing(_connect()) as c:
        out = [dict(r) for r in c.execute('SELECT * FROM imports ORDER BY id DESC')]
        for i in out:
            i['counts'] = {r[0]: r[1] for r in c.execute(
                'SELECT state, COUNT(*) FROM import_songs WHERE import_id=? GROUP BY state', (i['id'],))}
            i['sleeping'], i['blacklisted'] = c.execute(
                "SELECT COALESCE(SUM(blacklisted = 0 AND next_try > 0), 0), COALESCE(SUM(blacklisted > 0), 0) "
                "FROM import_songs WHERE import_id=? AND state='failed'", (i['id'],)).fetchone()
            i['albums'] = c.execute("SELECT COUNT(DISTINCT COALESCE(NULLIF(album_artist, ''), artist) || '|' || album) FROM import_songs WHERE import_id=?",
                                    (i['id'],)).fetchone()[0]
    return out


def get_import(iid: int) -> Optional[dict]:
    return next((i for i in imports() if i['id'] == iid), None)


def set_import(iid: int, **f) -> None:
    if set(f) - {'state', 'error', 'plex_key', 'jellyfin_key'}:
        raise ValueError('unknown field')
    with closing(_connect()) as c, c:
        c.execute(f"UPDATE imports SET {', '.join(k + '=?' for k in f)} WHERE id=?", (*f.values(), iid))


def import_songs(iid: int, state: str = '') -> List[dict]:
    with closing(_connect()) as c:
        return [dict(r) for r in c.execute("SELECT * FROM import_songs WHERE import_id=? AND (?='' OR state=?) ORDER BY pos",
                                           (iid, state, state))]


def set_songs(iid: int, positions: List[int], state: str, mbid: Optional[str] = None, song: Optional[str] = None) -> None:
    with closing(_connect()) as c, c:
        c.executemany('UPDATE import_songs SET state=?, mbid=COALESCE(?, mbid), song=COALESCE(?, song) '
                      'WHERE import_id=? AND pos=?', [(state, mbid, song, iid, p) for p in positions])


def open_songs() -> List[dict]:
    """Songs of imports (and requests) that are not in the library: what the Library lists next to its albums."""
    with closing(_connect()) as c:
        return [dict(r) for r in c.execute(
            "SELECT s.import_id, s.pos, s.artist, s.title, s.album, s.year, s.cover, s.state, s.wakes, s.next_try, s.blacklisted, "
            "i.name AS list, i.kind AS list_kind, i.added_at FROM import_songs s JOIN imports i ON i.id = s.import_id "
            "WHERE s.state != 'ready' ORDER BY i.id, s.pos")]


def delete_import_songs(iid: int, positions: List[int]) -> None:
    with closing(_connect()) as c, c:
        c.executemany('DELETE FROM import_songs WHERE import_id=? AND pos=?', [(iid, p) for p in positions])


def delete_import(iid: int) -> None:
    with closing(_connect()) as c, c:
        c.execute('DELETE FROM import_songs WHERE import_id=?', (iid,))
        c.execute('DELETE FROM imports WHERE id=?', (iid,))


def song_retries(iid: int, positions: List[int]) -> dict:
    """{pos: (wakes, blacklisted)} of these songs of an import."""
    with closing(_connect()) as c:
        return {r['pos']: (r['wakes'] or 0, r['blacklisted'] or 0) for r in c.execute(
            f"SELECT pos, wakes, blacklisted FROM import_songs WHERE import_id=? AND pos IN ({','.join('?' * len(positions))})",
            (iid, *positions))} if positions else {}


def set_song_retry(iid: int, positions: List[int], wakes: int, next_try: float, blacklisted: float) -> None:
    with closing(_connect()) as c, c:
        c.executemany('UPDATE import_songs SET wakes=?, next_try=?, blacklisted=? WHERE import_id=? AND pos=?',
                      [(wakes, next_try, blacklisted, iid, p) for p in positions])


def queue_view(now: float) -> dict:
    """What music is doing, for the Queue page: albums and songs being searched, downloading or sleeping (the
    soonest first), and how many are blacklisted."""
    with closing(_connect()) as c:
        albums = [dict(r) for r in c.execute(
            "SELECT a.mbid, a.artist, a.title, a.only, a.state, a.error, a.next_try, a.blacklisted, a.release_name, "
            "COALESCE(d.progress, 0) AS progress, COALESCE(d.selected, 0) AS selected, COALESCE(d.via, '') AS via, "
            "COALESCE(d.slsk, '') AS slsk "
            "FROM albums a LEFT JOIN downloads d ON d.mbid = a.mbid "
            "WHERE a.state IN (?, ?, ?) OR (a.state = ? AND a.blacklisted = 0 AND a.next_try > 0)",
            (WANTED, WORKING, DOWNLOADING, FAILED))]
        songs = [dict(r) for r in c.execute(
            "SELECT s.artist, s.title, s.next_try, s.wakes, i.name AS list FROM import_songs s JOIN imports i ON i.id = s.import_id "
            "WHERE s.state = 'failed' AND s.blacklisted = 0 AND s.next_try > 0")]
        waiting = c.execute("SELECT COUNT(*) FROM import_songs s JOIN imports i ON i.id = s.import_id "
                            "WHERE s.state = 'matched' AND i.state = 'fetching'").fetchone()[0]
        blacklisted = (c.execute('SELECT COUNT(*) FROM albums WHERE state = ? AND blacklisted > 0', (FAILED,)).fetchone()[0] +
                       c.execute("SELECT COUNT(*) FROM import_songs WHERE state = 'failed' AND blacklisted > 0").fetchone()[0])
    items = []
    for a in albums:
        only = json.loads(a['only'] or '[]')
        name = f"{a['artist']} - {only[0] if len(only) == 1 else a['title']}"
        if a['state'] == FAILED:
            status, sort = 'Sleeping', a['next_try']
        elif a['state'] == DOWNLOADING:
            where = 'Soulseek' if a['slsk'] else 'qBittorrent'
            status = f"Downloading on {where} {int(a['progress'] * 100)}%" if a['selected'] or a['via'] != 'local' else f'Waiting for {where}'
            sort = now - 1
        else:
            status, sort = ('Searching' if a['state'] == WORKING else 'Queued'), now - 2
        items.append({'name': name, 'kind': 'Song' if len(only) == 1 else 'Album', 'status': status,
                      'next_try': a['next_try'] if a['state'] == FAILED else 0, 'release': a['release_name'] or '', 'sort': sort})
    items += [{'name': f"{s['artist']} - {s['title']}", 'kind': 'Song', 'status': 'Sleeping', 'next_try': s['next_try'],
               'release': '', 'sort': s['next_try'], 'list': s['list']} for s in songs]
    # The same music twice (a Liked song and the same single asked for in Discover): one line, the most active state
    def rank(i):
        return 0 if i['status'].startswith('Downloading') else 1 if i['status'].startswith(('Searching', 'Waiting', 'Queued')) else 2
    merged = {}
    for i in sorted(items, key=rank):
        key = i['name'].lower()
        if key in merged:
            merged[key]['also'] = merged[key].get('also', 0) + 1
            merged[key]['list'] = merged[key].get('list') or i.get('list')
        else:
            merged[key] = i
    items = sorted(merged.values(), key=lambda i: i['sort'])
    return {'items': items, 'waiting': waiting, 'blacklisted': blacklisted}


def due_albums(now: float) -> List[str]:
    """Failed albums whose next search is due."""
    with closing(_connect()) as c:
        return [r[0] for r in c.execute('SELECT mbid FROM albums WHERE state=? AND next_try > 0 AND next_try <= ?', (FAILED, now))]


def due_songs(now: float) -> List[dict]:
    """Failed import songs whose next search is due: [{import_id, pos, wakes, blacklisted}]."""
    with closing(_connect()) as c:
        return [dict(r) for r in c.execute(
            "SELECT import_id, pos, wakes, blacklisted FROM import_songs WHERE state='failed' AND next_try > 0 AND next_try <= ?", (now,))]
