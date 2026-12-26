"""Symlink mode: follow Plex's scan activity so a folder scan isn't lost.

Plex accepts a partial scan request and can still not run it: two versions of a
movie finishing a minute apart (one per library) left the second one out of Plex
until a manual scan, with both requests accepted. Plex mode already asks Plex
whether it has each release and scans again; symlink mode sent the request and
never looked back.

Plex lists running library scans in /activities, so instead of guessing with
timers:

- a scan asked for while Plex is already scanning is held and sent the moment
  Plex is idle (``plex_busy`` / ``hold``);
- after a scan is sent, as soon as Plex is idle again it is asked for the newest
  video file in that folder; if it doesn't have it the folder is scanned again
  right away, at most RESCANS times (``sent``).

One daemon thread polls /activities every POLL seconds, only while a folder is
waiting. Nothing is kept across restarts: the symlink verification task still
catches anything missed then.
"""

import logging
import os
import threading
import time
from typing import Dict, Optional

from utilities.settings import get_setting
from . import sections_scan

logger = logging.getLogger(__name__)

POLL = 3                 # seconds between looks at /activities while something waits
SETTLE = 5               # after sending a scan, wait this long for Plex to start it
MAX_HOLD = 600           # Plex scanning longer than this: send a held scan anyway
MAX_AGE = 1800           # stop following a folder this long after it was first asked for
RESCANS = 2              # extra scans per folder at most

_VIDEO_EXTENSIONS = ('.mkv', '.mp4', '.avi', '.mov', '.m4v', '.ts', '.mpg', '.mpeg', '.wmv', '.flv', '.webm')

# directory -> {'type', 'first', 'state': 'held'|'sent', 'sent_at', 'rescans'}
_pending: Dict[str, Dict] = {}
_lock = threading.Lock()
_worker: Optional[threading.Thread] = None


def applies() -> bool:
    """Symlink mode (Plex mode has its own check in the Checking queue)."""
    return get_setting('File Management', 'file_collection_management') != 'Plex'


def plex_busy() -> Optional[bool]:
    """True while Plex is scanning a library right now (not cached); None if it didn't answer."""
    container = sections_scan._plex_json('/activities')
    if container is None:
        return None
    return any(str(a.get('type', '')).startswith('library.update.section')
               for a in container.get('Activity', []) or [])


def _key(directory: str) -> str:
    return os.path.abspath(os.path.normpath(directory))


def _remember(directory: str, item_type: Optional[str], state: str, now: float) -> None:
    key = _key(directory)
    with _lock:
        entry = _pending.get(key)
        if entry is None:
            _pending[key] = {'type': item_type, 'first': now, 'state': state,
                             'sent_at': now if state == 'sent' else None, 'rescans': 0}
        else:
            entry['type'] = entry['type'] or item_type
            if state == 'sent':
                entry['state'], entry['sent_at'] = 'sent', now
            elif entry['state'] != 'held':
                # Sent earlier, another file landed since: send again when Plex is idle.
                entry['state'], entry['sent_at'] = 'held', None
        if len(_pending) > 2000:
            oldest = min(_pending, key=lambda k: _pending[k]['first'])
            _pending.pop(oldest, None)
    _ensure_worker()


def hold(directory: str, item_type: Optional[str], now: Optional[float] = None) -> None:
    """Plex is scanning: send this folder's scan once it's done."""
    _remember(directory, item_type, 'held', time.time() if now is None else now)


def sent(directory: str, item_type: Optional[str], now: Optional[float] = None) -> None:
    """A scan of this folder was just sent: check it worked once Plex is idle."""
    _remember(directory, item_type, 'sent', time.time() if now is None else now)


def is_following(directory: str) -> bool:
    """A scan of this folder is held or sent and not yet confirmed: Plex hasn't had its chance at it."""
    with _lock:
        return _key(directory) in _pending


def _newest_video(directory: str) -> Optional[str]:
    """Name of the most recently linked video file in ``directory``, or None."""
    newest, newest_at = None, -1.0
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if not entry.name.lower().endswith(_VIDEO_EXTENSIONS):
                    continue
                try:
                    at = entry.stat(follow_symlinks=False).st_mtime
                except OSError:
                    continue
                if at > newest_at:
                    newest, newest_at = entry.name, at
    except OSError:
        return None
    return newest


def _send(key: str, entry: Dict) -> None:
    try:
        from .update import plex_update_item
        plex_update_item({'full_path': key, 'location_on_disk': key,
                          'type': entry['type'], '_scan_recheck': True})
    except Exception as e:
        logger.warning(f"[ScanRecheck] Scan of {key} failed: {e}")


def _set(key: str, **values) -> None:
    with _lock:
        live = _pending.get(key)
        if live is not None:
            live.update(values)


def _forget(key: str) -> None:
    with _lock:
        _pending.pop(key, None)


def run_once(now: Optional[float] = None) -> None:
    """One look at Plex: send held scans when it's idle, check the ones it finished."""
    now = time.time() if now is None else now
    with _lock:
        entries = [(k, dict(v)) for k, v in _pending.items()]
    if not entries:
        return

    for key, entry in entries:
        if now - entry['first'] >= MAX_AGE:
            logger.info(f"[ScanRecheck] Stopped following {key} (Plex busy or not answering for "
                        f"{MAX_AGE // 60} min)")
            _forget(key)
    entries = [(k, e) for k, e in entries if now - e['first'] < MAX_AGE]

    busy = plex_busy()
    if busy is None:
        return                      # Plex didn't answer: look again next poll
    if busy:
        # A held scan waits for Plex to finish, unless it has been scanning for ages.
        for key, entry in entries:
            if entry['state'] == 'held' and now - entry['first'] >= MAX_HOLD:
                logger.info(f"[ScanRecheck] Plex still scanning after {MAX_HOLD // 60} min; scanning {key} anyway")
                _set(key, state='sent', sent_at=now)
                _send(key, entry)
        return

    for key, entry in entries:
        if entry['state'] == 'held':
            logger.info(f"[ScanRecheck] Plex finished scanning; scanning {key} now")
            _set(key, state='sent', sent_at=now)
            _send(key, entry)
            continue
        if now - (entry['sent_at'] or now) < SETTLE:
            continue                # give Plex a moment to start the scan
        filename = _newest_video(key)
        if not filename:
            _forget(key)
            continue
        plex_type = 'movie' if entry['type'] == 'movie' else 'episode'
        found = sections_scan.find_plex_items_by_filename(filename, plex_type)
        if found is None:
            continue                # Plex didn't answer: look again next poll
        if found:
            logger.debug(f"[ScanRecheck] Plex added {filename}")
            _forget(key)
            continue
        if entry['rescans'] >= RESCANS:
            logger.warning(f"[ScanRecheck] Plex still doesn't have {filename} after {RESCANS} extra "
                           f"scan(s) of {key}; leaving it to the symlink verification task")
            _forget(key)
            continue
        logger.info(f"[ScanRecheck] Plex finished but didn't add {filename}; scanning {key} again")
        _set(key, state='sent', sent_at=now, rescans=entry['rescans'] + 1)
        _send(key, entry)


def _loop() -> None:
    global _worker
    while True:
        time.sleep(POLL)
        try:
            run_once()
        except Exception as e:
            logger.warning(f"[ScanRecheck] Check failed: {e}")
        with _lock:
            if not _pending:
                _worker = None
                return


def _ensure_worker() -> None:
    global _worker
    with _lock:
        if _worker is not None and _worker.is_alive():
            return
        _worker = threading.Thread(target=_loop, name='plex-scan-recheck', daemon=True)
        _worker.start()
