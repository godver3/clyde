"""music.db: the requested albums."""

import json
import os
import sqlite3
import time
from contextlib import closing
from typing import List, Optional

WANTED, WORKING, READY, FAILED = 'wanted', 'working', 'ready', 'failed'
_JSON = ('tracks', 'files', 'tried', 'only', 'before')  # only: song titles to link ([] = the whole album);
# before: what `only` was, to go back to when an addition can't be had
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
