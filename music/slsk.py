"""Soulseek (through slskd's web API) for music no one has cached (Settings -> Music -> Soulseek, opt-in).

People share their own music folders on Soulseek: exact single files, remixes and old versions that torrents lack.
A search answers within seconds with each file's length and bitrate, so the right version is known before anything is
downloaded. Used by music/local.py before qBittorrent: an item first gets one Soulseek round; when nothing there
works, its torrents are tried. slskd is meant to run behind the VPN (gluetun), like qBittorrent.
"""

import json
import logging
import os
import time
import uuid
from typing import List, Optional

import requests

from music import match
from utilities.settings import get_setting

logger = logging.getLogger(__name__)
SECTION = 'Music'
SEARCH_COLLECT = 15  # seconds slskd collects answers
SEARCH_WAIT = 45  # seconds until the search must have finished
TRIES = 5  # users tried per item
QUEUED_WAIT = 20 * 60  # a user who has not started sending after this long: the next one
STALLED = 30 * 60  # no progress for this long: the next one
_QUALITY_ORDER = {'flac': ['hires', 'flac', 'mp3'], 'hires': ['hires', 'flac', 'mp3'], 'mp3': ['mp3', 'flac', 'hires']}


def settings() -> dict:
    return {'on': bool(get_setting(SECTION, 'slsk_on', False)),
            'url': (get_setting(SECTION, 'slsk_url', '') or '').strip().rstrip('/'),
            'key': get_setting(SECTION, 'slsk_key', '') or '',
            'path': (get_setting(SECTION, 'slsk_path', '') or '').strip().rstrip('/')}


def available(cfg: Optional[dict] = None) -> bool:
    cfg = cfg or settings()
    return cfg['on'] and bool(cfg['url'] and cfg['key'] and cfg['path'])


class SlskError(Exception):
    pass


def _call(cfg: dict, method: str, path: str, **kw):
    r = requests.request(method, f"{cfg['url']}/api/v0/{path}", headers={'X-API-Key': cfg['key']}, timeout=20, **kw)
    if r.status_code >= 400:
        raise SlskError(f'slskd {path}: HTTP {r.status_code}')
    return r.json() if r.content and 'json' in (r.headers.get('Content-Type') or '') else None


def version(cfg: dict) -> str:
    info = _call(cfg, 'get', 'application') or {}
    v = info.get('version') or {}
    return (v.get('current') if isinstance(v, dict) else v) or 'slskd'


def connected(cfg: dict) -> bool:
    info = _call(cfg, 'get', 'application') or {}
    state = str((info.get('server') or {}).get('state') or '')
    return 'LoggedIn' in state or 'Connected' in state


def search(cfg: dict, text: str) -> List[dict]:
    """[{username, files, free, speed, queue}] of everyone who answered. slskd collects for SEARCH_COLLECT seconds and
    only hands the answers out once the search is finished: read before that, there are none (live, every song looked
    missing when a search ran a few seconds over a fixed wait)."""
    sid = str(uuid.uuid4())
    _call(cfg, 'post', 'searches', json={'id': sid, 'searchText': text, 'searchTimeout': SEARCH_COLLECT * 1000,
                                         'responseLimit': 250, 'fileLimit': 20000})
    deadline, done = time.time() + SEARCH_WAIT, False
    while time.time() < deadline:
        time.sleep(2)
        info = _call(cfg, 'get', f'searches/{sid}') or {}
        if info.get('isComplete') or 'Completed' in str(info.get('state') or ''):
            done = True
            break
    if not done:
        raise SlskError(f'the search for "{text}" did not finish in {SEARCH_WAIT} s')
    responses = _call(cfg, 'get', f'searches/{sid}/responses') or []
    try:
        _call(cfg, 'delete', f'searches/{sid}')
    except Exception:
        pass
    return [{'username': r['username'], 'files': [f for f in r.get('files') or [] if not f.get('isLocked')],
             'free': bool(r.get('hasFreeUploadSlot')), 'speed': int(r.get('uploadSpeed') or 0), 'queue': int(r.get('queueLength') or 0)}
            for r in responses if r.get('username')]


def _audio(name: str) -> bool:
    from debrid.common import is_audio_file
    return is_audio_file(name)


def _parts(path: str) -> List[str]:
    return [p for p in path.replace('\\', '/').split('/') if p]


def _quality(f: dict) -> str:
    name = f['filename'].lower()
    if name.endswith('.flac') or name.endswith('.alac') or name.endswith('.wav'):
        return 'hires' if '24bit' in name.replace('-', '').replace(' ', '') or (f.get('bitDepth') or 16) > 16 else 'flac'
    return 'mp3'


def song_candidates(results: List[dict], artist: str, title: str, ms: int, prefer: str, other_versions: bool) -> List[dict]:
    """One file per user: its name names the song, the path the artist; the right length (same version), the wanted
    quality, a free upload slot and speed first."""
    from music.worker import OTHER_VERSION_MOST, OTHER_VERSIONS, same_version
    words, by = set(match.normalize(title)), set(match.normalize(match.primary_artist(artist)))
    order, out = _QUALITY_ORDER.get(prefer, _QUALITY_ORDER['flac']), []
    for r in results:
        best = None
        for f in r['files']:
            parts = _parts(f['filename'])
            name, where = set(match.normalize(os.path.splitext(parts[-1])[0])), set(match.normalize(' '.join(parts)))
            if not _audio(parts[-1]) or not words <= name or not by <= where:
                continue
            if (name - words - by) & OTHER_VERSIONS - words:
                continue  # a remix or live take of it
            length = int(f.get('length') or 0) * 1000
            exact = bool(ms and length and same_version(length, ms))
            if ms and length and not exact and not (other_versions and abs(length - ms) <= ms * OTHER_VERSION_MOST):
                continue
            q = _quality(f)
            rank = (not exact if ms else False, order.index(q) if q in order else 9, not r['free'], r['queue'], -r['speed'])
            if best is None or rank < best[0]:
                best = (rank, {'username': r['username'], 'files': [{'filename': f['filename'], 'size': int(f.get('size') or 0)}],
                               'quality': q, 'name': parts[-1], 'exact': exact})
        if best:
            out.append(best)
    return [c for _, c in sorted(out, key=lambda x: x[0])]


def album_candidates(results: List[dict], artist: str, album: str, tracks: int, prefer: str) -> List[dict]:
    """A user's folder that is the album: its path names the artist and album, and holds about its track count."""
    order, out = _QUALITY_ORDER.get(prefer, _QUALITY_ORDER['flac']), []
    for r in results:
        folders = {}
        for f in r['files']:
            parts = _parts(f['filename'])
            if _audio(parts[-1]):
                folders.setdefault('\\'.join(parts[:-1]), []).append(f)
        for folder, files in folders.items():
            if not match.matches(' '.join(_parts(folder)[-3:]), artist, album):
                continue
            if tracks and not (tracks * 0.9 <= len(files) <= tracks * 2):
                continue
            q = max((_quality(f) for f in files), key=lambda x: -order.index(x) if x in order else -9)
            rank = (order.index(q) if q in order else 9, not r['free'], r['queue'], -r['speed'])
            out.append((rank, {'username': r['username'], 'files': [{'filename': f['filename'], 'size': int(f.get('size') or 0)} for f in files],
                               'quality': q, 'name': _parts(folder)[-1], 'exact': True}))
    return [c for _, c in sorted(out, key=lambda x: x[0])]


def download(cfg: dict, pick: dict) -> None:
    _call(cfg, 'post', f"transfers/downloads/{requests.utils.quote(pick['username'], safe='')}", json=pick['files'])


def transfers(cfg: dict, username: str) -> List[dict]:
    """The user's transfers to us: [{filename, state, percentComplete, bytesTransferred}]."""
    body = _call(cfg, 'get', f"transfers/downloads/{requests.utils.quote(username, safe='')}") or {}
    return [f for d in body.get('directories') or [] for f in d.get('files') or []]


def cancel(cfg: dict, username: str, files: List[str]) -> None:
    try:
        for t in transfers(cfg, username):
            if t['filename'] in files:
                _call(cfg, 'delete', f"transfers/downloads/{requests.utils.quote(username, safe='')}/{t['id']}?remove=true")
    except Exception as exc:
        logger.debug('cancelling Soulseek transfers of %s: %s', username, exc)


def local_path(cfg: dict, remote: str) -> str:
    """Where slskd put a finished file: <downloads>/<the remote folder's name>/<file>; found by name if not there."""
    parts = _parts(remote)
    guess = os.path.join(cfg['path'], *(parts[-2:] if len(parts) > 1 else parts))
    if os.path.isfile(guess):
        return guess
    for d, _, fs in os.walk(cfg['path']):
        if parts[-1] in fs and '.incomplete' not in d:
            return os.path.join(d, parts[-1])
    return ''


def encode(pick: dict) -> str:
    return json.dumps(pick)
