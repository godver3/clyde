"""Music follows the queues' rules for what is not found, so nothing is searched for forever.

Like a film or show in Sleeping, a failed album or song is searched again after Queue -> Sleep Duration (growing
after repeated wakes, queues/sleeping_queue.sleep_for_wake), up to Queue -> Wake Limit times (-1: never sleeps). Then
it is blacklisted. A blacklisted one is searched again after Queue -> Blacklist Duration days only when automatic
unblacklisting is on (Debug -> disable_unblacklisting off), as in queues/blacklisted_queue.py. Asking for it again by
hand (Try again, an import's Retry, a new request) starts it over.
"""

import logging
import time
from datetime import datetime, timedelta

from music import store
from utilities.settings import get_setting

logger = logging.getLogger(__name__)
DAY = 86400


def _int(section: str, key: str, default: int) -> int:
    try:
        return int(get_setting(section, key, default))
    except (TypeError, ValueError):
        return default


def after_failure(wakes: int, counts: bool = True) -> dict:
    """The retry fields for something not found after `wakes` wakes. counts=False: it could not be searched at all
    (music off, the mount down), so it only sleeps and uses no wake."""
    from queues.sleeping_queue import NEVER_SLEEP, get_global_wake_limit, sleep_for_wake
    now, wakes = time.time(), int(wakes or 0)
    base = timedelta(minutes=max(10, _int('Queue', 'sleep_duration_minutes', 30)))
    limit = get_global_wake_limit()
    if not counts or (limit != NEVER_SLEEP and wakes < limit):
        return {'wakes': wakes, 'next_try': now + sleep_for_wake(base, wakes).total_seconds(), 'blacklisted': 0}
    days = _int('Queue', 'blacklist_duration', 30)
    again = not get_setting('Debug', 'disable_unblacklisting', True) and days > 0
    return {'wakes': wakes, 'next_try': now + days * DAY if again else 0, 'blacklisted': now}


def describe(fields: dict) -> str:
    """For the error text: when it is searched again."""
    from queues.sleeping_queue import NEVER_SLEEP, get_global_wake_limit
    if fields['blacklisted']:
        if not fields['next_try']:
            return 'Blacklisted.'
        return f"Blacklisted until {datetime.fromtimestamp(fields['next_try']):%Y-%m-%d}."
    limit = get_global_wake_limit()
    of = f" (wake {fields['wakes'] + 1} of {limit})" if limit != NEVER_SLEEP else ''
    return f"Sleeping: searched again at {datetime.fromtimestamp(fields['next_try']):%H:%M}{of}."


def fail_album(mbid: str, error: str, counts: bool = True) -> None:
    album = store.get(mbid)
    if not album:
        return
    if album['only']:  # songs for an import or a request: each song sleeps on its own (fail_songs)
        return store.update(mbid, state=store.FAILED, error=error)
    fields = after_failure(album.get('wakes') or 0, counts)
    store.update(mbid, state=store.FAILED, error=f'{error} {describe(fields)}'[:300], **fields)
    if fields['blacklisted'] and not album.get('blacklisted'):
        logger.info('%s - %s: blacklisted after %d wakes', album['artist'], album['title'], fields['wakes'])


def fail_songs(iid: int, positions: list) -> None:
    """Mark these songs of an import failed; each sleeps or is blacklisted by its own wakes."""
    for pos, (wakes, _) in store.song_retries(iid, positions).items():
        fields = after_failure(wakes)
        store.set_songs(iid, [pos], 'failed')
        store.set_song_retry(iid, [pos], **fields)


def reset_songs(iid: int, positions: list) -> None:
    """Asked for again by hand: a new start, with no wakes used."""
    store.set_song_retry(iid, positions, 0, 0, 0)


def wake_due() -> None:
    """Search again for what is due. Runs with the download watcher (music/worker.watch_downloads)."""
    from music import importer
    now = time.time()
    for mbid in store.due_albums(now):
        wake_album(mbid)
    woken = {}
    for s in store.due_songs(now):
        i = store.get_import(s['import_id'])
        if not i or i['state'] == 'paused':  # paused by hand: it waits for Continue
            continue
        # A wake from the blacklist starts the count over (the queues' unblacklisting does the same).
        store.set_song_retry(s['import_id'], [s['pos']], 0 if s['blacklisted'] else s['wakes'] + 1, 0, 0)
        store.set_songs(s['import_id'], [s['pos']], 'matched')
        woken.setdefault(s['import_id'], []).append(s['pos'])
    for iid, positions in woken.items():
        logger.info('import %s: %d songs not found before are searched again', iid, len(positions))
        if store.get_import(iid)['state'] != 'fetching':
            store.set_import(iid, state='fetching', error='')
        importer.start(iid)


def wake_album(mbid: str) -> bool:
    """Search again for a failed album that is sleeping (a blacklisted one only once its time is up). False: not now."""
    from music import worker
    album = store.get(mbid)
    if not album or album['state'] != store.FAILED:
        return False
    if album.get('blacklisted') and not (album.get('next_try') and album['next_try'] <= time.time()):
        return False
    wakes = 0 if album.get('blacklisted') else (album.get('wakes') or 0) + 1
    store.update(mbid, state=store.WANTED, error='', tried=[], wakes=wakes, next_try=0, blacklisted=0)
    logger.info('%s - %s: searched again (wake %d)', album['artist'], album['title'], wakes)
    worker.start(mbid)
    return True
