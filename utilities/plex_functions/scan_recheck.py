"""Symlink mode: make sure Plex really added what a folder scan was asked for.

Plex accepts a partial scan request and can still not run it: two versions of a
movie finishing a minute apart (one per library) left the second one out of Plex
until a manual scan, with both requests accepted. Plex mode already asks Plex
whether it has each release and scans again; symlink mode sent one scan and
never looked back.

So each folder Plex was asked to scan in symlink mode is remembered here. A few
minutes later (once Plex isn't scanning) Plex is asked for the newest video file
in that folder; if it doesn't have it, the folder is scanned again, at most
RESCANS times. One daemon thread runs only while something is waiting; nothing
is kept across restarts.
"""

import logging
import os
import threading
import time
from typing import Dict, Optional

from utilities.settings import get_setting
from . import sections_scan

logger = logging.getLogger(__name__)

CHECK_DELAY = 300        # first look this long after the scan
BUSY_DELAY = 60          # Plex scanning or not answering: look again this much later
MAX_AGE = 3600           # stop looking at a folder this long after its scan
RESCANS = 2              # scans asked again per folder at most
POLL = 30

_VIDEO_EXTENSIONS = ('.mkv', '.mp4', '.avi', '.mov', '.m4v', '.ts', '.mpg', '.mpeg', '.wmv', '.flv', '.webm')

# directory -> {'type', 'first', 'due', 'rescans'}
_pending: Dict[str, Dict] = {}
_lock = threading.Lock()
_worker: Optional[threading.Thread] = None


def _enabled() -> bool:
    return get_setting('File Management', 'file_collection_management') != 'Plex'


def schedule_recheck(directory: str, item_type: Optional[str], now: Optional[float] = None) -> None:
    """Remember that Plex was asked to scan ``directory`` (symlink mode only)."""
    if not directory or not _enabled():
        return
    now = time.time() if now is None else now
    key = os.path.abspath(os.path.normpath(directory))
    with _lock:
        entry = _pending.get(key)
        if entry is None:
            _pending[key] = {'type': item_type, 'first': now, 'due': now + CHECK_DELAY, 'rescans': 0}
        else:
            # Another file landed in a folder that's already waiting: look after
            # this scan too, keeping the rescan count and the age limit.
            entry['due'] = max(entry['due'], now + CHECK_DELAY)
            entry['type'] = entry['type'] or item_type
        if len(_pending) > 2000:
            oldest = min(_pending, key=lambda k: _pending[k]['first'])
            _pending.pop(oldest, None)
    _ensure_worker()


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


def _plex_type(item_type: Optional[str]) -> str:
    return 'movie' if item_type == 'movie' else 'episode'


def run_due_rechecks(now: Optional[float] = None) -> None:
    """Check every folder whose time has come; rescan the ones Plex doesn't have."""
    now = time.time() if now is None else now
    with _lock:
        due = [(k, dict(v)) for k, v in _pending.items() if v['due'] <= now]
    if not due:
        return

    if sections_scan.plex_is_scanning() is not False:
        # Scanning (a rescan now could be dropped like the first) or not answering.
        with _lock:
            for key, entry in due:
                live = _pending.get(key)
                if live is None:
                    continue
                if now - live['first'] >= MAX_AGE:
                    logger.info(f"[ScanRecheck] Gave up waiting for Plex to be idle to check {key}")
                    _pending.pop(key, None)
                else:
                    live['due'] = now + BUSY_DELAY
        return

    for key, entry in due:
        filename = _newest_video(key)
        if not filename:
            _forget(key)
            continue
        found = sections_scan.find_plex_items_by_filename(filename, _plex_type(entry['type']))
        if found is None:
            _postpone_or_forget(key, now)
            continue
        if found:
            logger.debug(f"[ScanRecheck] Plex has {filename}")
            _forget(key)
            continue
        if entry['rescans'] >= RESCANS or now - entry['first'] >= MAX_AGE:
            logger.warning(f"[ScanRecheck] Plex still doesn't have {filename} after "
                           f"{entry['rescans']} extra scan(s) of {key}; giving up")
            _forget(key)
            continue
        logger.info(f"[ScanRecheck] Plex didn't add {filename}; scanning {key} again")
        with _lock:
            live = _pending.get(key)
            if live is not None:
                live['rescans'] += 1
                live['due'] = now + CHECK_DELAY
        try:
            from .update import plex_update_item
            plex_update_item({'full_path': key, 'location_on_disk': key,
                              'type': entry['type'], '_scan_recheck': True})
        except Exception as e:
            logger.warning(f"[ScanRecheck] Rescan of {key} failed: {e}")


def _forget(key: str) -> None:
    with _lock:
        _pending.pop(key, None)


def _postpone_or_forget(key: str, now: float) -> None:
    with _lock:
        live = _pending.get(key)
        if live is None:
            return
        if now - live['first'] >= MAX_AGE:
            _pending.pop(key, None)
        else:
            live['due'] = now + BUSY_DELAY


def _loop() -> None:
    global _worker
    while True:
        time.sleep(POLL)
        try:
            run_due_rechecks()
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
