"""music.db: the requested albums."""

import json
import os
import sqlite3
import time
from contextlib import closing
from typing import List, Optional

WANTED, WORKING, READY, FAILED = 'wanted', 'working', 'ready', 'failed'
_JSON = ('tracks', 'files', 'tried', 'only', 'before', 'songs')  # only: song titles to link ([] = the whole album);
# before: what `only` was, to go back to when an addition can't be had; songs: [title, link] pairs
_FIELDS = frozenset({'artist', 'title', 'year', 'kind', 'cover', 'state', 'error', 'job_id', 'release_name', 'folder',
                     'quality', *_JSON})


def _path() -> str:
    return os.path.join(os.environ.get('USER_DB_CONTENT', '/user/db_content'), 'music.db')


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_path(), timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute('''CREATE TABLE IF NOT EXISTS albums (
        mbid TEXT PRIMARY KEY, artist TEXT NOT NULL, title TEXT NOT NULL, year TEXT, kind TEXT, cover TEXT,
        state TEXT NOT NULL, error TEXT, job_id TEXT, release_name TEXT, folder TEXT, quality TEXT,
        tracks TEXT, files TEXT, tried TEXT, only TEXT, before TEXT, added_at REAL, updated_at REAL)''')
    if 'songs' not in {r['name'] for r in conn.execute('PRAGMA table_info(albums)')}:
        conn.execute('ALTER TABLE albums ADD COLUMN songs TEXT')
    conn.execute('''CREATE TABLE IF NOT EXISTS imports (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL, state TEXT NOT NULL, error TEXT, plex_key TEXT, added_at REAL)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS import_songs (
        import_id INTEGER NOT NULL, pos INTEGER NOT NULL, title TEXT, artist TEXT, album TEXT, album_artist TEXT, isrc TEXT,
        mbid TEXT, song TEXT, state TEXT NOT NULL, PRIMARY KEY (import_id, pos))''')
    return conn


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
            'INSERT OR IGNORE INTO albums (mbid, artist, title, year, kind, cover, state, only, added_at, updated_at) '
            'VALUES (?,?,?,?,?,?,?,?,?,?)',
            (mbid, f['artist'], f['title'], f.get('year', ''), f.get('kind', ''), f.get('cover', ''), WANTED,
             json.dumps(f.get('only') or []), now, now)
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


def has_job(job_id: str) -> bool:
    with closing(_connect()) as c:
        return c.execute('SELECT 1 FROM albums WHERE job_id=?', (job_id,)).fetchone() is not None


def delete(mbid: str) -> None:
    with closing(_connect()) as c, c:
        c.execute('DELETE FROM albums WHERE mbid=?', (mbid,))


# ---- imported playlists (Exportify) -------------------------------------------
# import: matching -> matched (waits for the user) -> fetching -> done; or paused
# song: new -> matched | nomatch; matched -> ready | failed

def add_import(name: str, songs: List[dict]) -> int:
    with closing(_connect()) as c, c:
        iid = c.execute("INSERT INTO imports (name, state, added_at) VALUES (?, 'matching', ?)", (name, time.time())).lastrowid
        c.executemany("INSERT INTO import_songs (import_id, pos, title, artist, album, album_artist, isrc, state) "
                      "VALUES (?,?,?,?,?,?,?,'new')",
                      [(iid, n, s['title'], s['artist'], s['album'], s['album_artist'], s['isrc']) for n, s in enumerate(songs)])
    return iid


def imports() -> List[dict]:
    with closing(_connect()) as c:
        out = [dict(r) for r in c.execute('SELECT * FROM imports ORDER BY id DESC')]
        for i in out:
            i['counts'] = {r[0]: r[1] for r in c.execute(
                'SELECT state, COUNT(*) FROM import_songs WHERE import_id=? GROUP BY state', (i['id'],))}
            i['albums'] = c.execute('SELECT COUNT(DISTINCT mbid) FROM import_songs WHERE import_id=? AND mbid IS NOT NULL',
                                    (i['id'],)).fetchone()[0]
    return out


def get_import(iid: int) -> Optional[dict]:
    return next((i for i in imports() if i['id'] == iid), None)


def set_import(iid: int, **f) -> None:
    if set(f) - {'state', 'error', 'plex_key'}:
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


def delete_import(iid: int) -> None:
    with closing(_connect()) as c, c:
        c.execute('DELETE FROM import_songs WHERE import_id=?', (iid,))
        c.execute('DELETE FROM imports WHERE id=?', (iid,))
