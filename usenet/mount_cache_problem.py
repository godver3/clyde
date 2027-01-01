"""Notices when cli_mount can't write to its cache disk, and pauses NZB work meanwhile.

cli_mount streams through a cache folder. When that disk turns read-only (a failing
drive), fills up or loses its permissions, every new download fails or can't be
played, and each failure looked like a broken release: bugas lost about 60 good
releases to the not-wanted list in one morning. Clyde can't see that disk, but
cli_mount logs every failed write, so its log is read before a release is blamed.

Only cli_mount is covered. The built-in mount streams on without its cache, and the
other mounts have no log to read.
"""
import logging
import re
import threading
import time
from datetime import datetime, timedelta
from typing import Optional

RECHECK_SECONDS = 60        # while paused
WATCH_SECONDS = 5 * 60      # otherwise, from the health check tick
MIN_GAP_SECONDS = 10        # a tick full of failures reads the log once
# No new failed write for this long: try again. If the disk is still bad the next
# download logs a new one and the pause comes back, with nothing marked broken.
QUIET_SECONDS = 10 * 60

_LINES = 200
_WHY = r'(read-only file system|no space left on device|input/output error|permission denied)'
# Go path errors: "mkdir /cache/streams/x: read-only file system"
_WRITE = re.compile(r'\b(?:mkdir|mkdirall|mkdirtemp|createtemp|open|write|pwrite|truncate|rename|fallocate) '
                    r'(/.+?): ' + _WHY, re.IGNORECASE)
# A failed cleanup only proves something when the whole disk is read-only.
_REMOVE = re.compile(r'\b(?:remove|unlink|unlinkat|rmdir) (/.+?): (read-only file system)', re.IGNORECASE)
_CACHE = re.compile(r'\bcache\b', re.IGNORECASE)
_STAMP = re.compile(r'(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d)')

_MESSAGES = {
    'read-only file system': "cli_mount's cache disk is read-only ({})",
    'no space left on device': "cli_mount's cache disk is full ({})",
    'input/output error': "cli_mount's cache disk has read/write errors ({})",
    'permission denied': "cli_mount isn't allowed to write to its cache folder ({})",
}

_lock = threading.RLock()
_problem: Optional[str] = None
_last_check = None          # monotonic
_evidence = None            # newest failed write seen
_evidence_at = 0.0          # monotonic, when it was first seen
_held = set()               # torrent/job ids whose playability check failed meanwhile


def reset() -> None:
    global _problem, _last_check, _evidence, _evidence_at
    with _lock:
        _problem, _last_check, _evidence, _evidence_at = None, None, None, 0.0
        _held.clear()


def current() -> Optional[str]:
    """The problem as last seen, or None. Never makes a request."""
    return _problem


def check() -> Optional[str]:
    """Ask cli_mount's log whether its cache can be written to. Call it before a
    failed download is blamed on its release. Returns the problem or None."""
    global _problem, _last_check
    with _lock:
        now = time.monotonic()
        gap = RECHECK_SECONDS if _problem else MIN_GAP_SECONDS
        if _last_check is not None and now - _last_check < gap:
            return _problem
        _last_check = now
        try:
            found = _read_problem(now)
        except Exception as e:
            logging.debug(f"[MountCache] Could not read cli_mount's log: {e}")
            return _problem  # no answer is no news
        if found and found != _problem:
            logging.error(f'[MountCache] {found}. New NZB downloads are paused; no release is marked broken for it')
        elif _problem and not found:
            logging.info("[MountCache] No failed writes to cli_mount's cache lately; NZB downloads resume")
            _held.clear()
        _problem = found
        return _problem


def watch() -> Optional[str]:
    """Regular look from the health check tick: shows the problem before a download
    runs into it, and ends the pause."""
    if not _problem and _last_check is not None and time.monotonic() - _last_check < WATCH_SECONDS:
        return None
    return check()


def hold_failed_check(torrent_id) -> bool:
    """True when a failed playability check says nothing about the file because the
    cache is broken. The item then waits in Checking and is tested again later."""
    problem = check()
    if not problem:
        return False
    with _lock:
        _held.add(str(torrent_id))
    logging.warning(f'[MountCache] {torrent_id} failed its playability check, but {problem}; keeping it in Checking')
    return True


def is_held(torrent_id) -> bool:
    return bool(_problem) and str(torrent_id) in _held


def _read_problem(now: float) -> Optional[str]:
    global _evidence, _evidence_at
    from usenet import get_usenet_client
    from usenet.climount_client import CliMountClient
    client = get_usenet_client()
    # type(): the built-in mount's client is a subclass
    if type(client) is not CliMountClient or not client.is_enabled():
        return None

    lines = []
    for level in ('warn', 'error'):
        lines += client.fetch_logs(lines=_LINES, level=level).get('lines') or []
    newest = max((found for found in map(_failed_write, lines) if found), default=None)
    if newest is None:
        return None
    stamp, line, message = newest

    if line != _evidence:
        # Compared with cli_mount's own newest line: its clock may be in another time zone.
        last = client.fetch_logs(lines=1).get('lines') or []
        latest = max((s for s in map(_stamp, last + lines) if s), default=stamp)
        _evidence = line
        # An old line (Clyde just started) counts from when it was written.
        _evidence_at = now - max(0.0, (latest - stamp) / timedelta(seconds=1))
    return message if now - _evidence_at < QUIET_SECONDS else None


def _stamp(line: str) -> Optional[datetime]:
    m = _STAMP.search(line[:40])
    return datetime.fromisoformat(m.group(1)) if m else None


def _failed_write(line: str):
    """(time, line, message) when the line is a failed write to the cache, else None."""
    if not _CACHE.search(line):
        return None
    m = _WRITE.search(line) or _REMOVE.search(line)
    stamp = _stamp(line)
    if not m or not stamp:
        return None
    folder = re.split(r'/(?:dfs|streams)(?:/|$)', m.group(1))[0] or m.group(1)
    return stamp, line, _MESSAGES[m.group(2).lower()].format(folder)
