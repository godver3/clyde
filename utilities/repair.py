"""The one thing a repair does, for usenet and debrid alike: send the broken rows
back to Wanted.

Detection lives elsewhere (the mount's broken list, the rolling repair scan, the
Checking play test, Plex reported issues). Once a file is proven broken, the
release is blocked and the row goes back to Wanted through
move_to_wanted_for_replacement, the same reset Replace and Plex reported issues
use: the old file is saved in replaced_files and keeps its place in the media
server until the normal Wanted -> Scraping -> Adding -> Checking pipeline
collects a replacement. Post-processing then removes the old file and, once the
media server has scanned the new one in, its dead version
(cleanup_files_replaced_by_move_to_wanted). Nothing here touches the media
server, so a repaired item never comes back as "recently added".
"""

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

# Rows a broken report may send back to Wanted. Wanted/Scraping/Adding rows have
# no file of their own yet and are already looking for a release.
REPAIRABLE_STATES = ('Collected', 'Checking', 'Upgrading')

# Outcomes that describe a broken release rather than a change to the library:
# the mount keeps reporting the release until it is cleared, so they are logged
# once a day instead of on every check.
_ONCE_A_DAY = 24


def protocol_of(row: dict) -> str:
    """'usenet' for rows filled by an NZB job, 'debrid' for torrents."""
    return 'usenet' if str(row.get('filled_by_torrent_id') or '').startswith('nzb:') else 'debrid'


def activity_id(protocol: str, release_id: str) -> str:
    """The broken_nzb_id the activity log keys a release by ('debrid:' marks torrents)."""
    release_id = str(release_id or '')
    if protocol == 'debrid' and release_id and not release_id.startswith('debrid:'):
        return f'debrid:{release_id}'
    return release_id


def _bare_release_id(release_id) -> str:
    release_id = str(release_id or '').strip()
    for prefix in ('debrid:', 'nzb:'):
        if release_id.startswith(prefix):
            release_id = release_id[len(prefix):]
    return release_id.lower()


def _same_name(a, b) -> bool:
    return bool(a and b) and os.path.basename(str(a)).strip().lower() == os.path.basename(str(b)).strip().lower()


def _folder_key(name) -> str:
    """A release folder name to compare by: cli_mount names single-file releases
    without the extension."""
    name = str(name or '').strip().lower()
    stem, ext = os.path.splitext(name)
    return stem if ext in ('.mkv', '.mp4', '.avi', '.m4v', '.ts', '.m2ts', '.wmv', '.mov') else name


def plays_from_folder(row: dict, folder: str, file_name: str = '') -> bool:
    """Whether a torrent row's file is in this folder on the mount (and is this file).
    The mount keeps one folder per release name, so this holds even when the torrent
    there has another hash than the one the row was filled by. A symlink that can be
    read decides; otherwise the recorded paths do."""
    folder = _folder_key(folder)
    if not folder or protocol_of(row) == 'usenet':
        return False
    location = row.get('location_on_disk')
    paths = [row.get('original_path_for_symlink'), location]
    try:
        if location and os.path.islink(location):
            paths = [os.readlink(location)]
    except OSError:
        pass
    for path in paths:
        parent, name = os.path.split(str(path or '').replace('\\', '/'))
        if _folder_key(os.path.basename(parent)) == folder and (not file_name or _same_name(name, file_name)):
            return True
    return False


def rows_waiting_on(release_id: str, file_name: str = '', folder: str = '') -> list:
    """Ids of rows already sent back to Wanted off this release that are still
    waiting for a replacement (the release is in their replaced_files). The
    mount keeps reporting a broken release until the replacement's cleanup
    removes it; those reports need nothing more. With file_name, only rows that
    played that file count, so another broken file of the same pack is still
    repaired. With folder (a torrent's folder on the mount), rows whose old file is
    in it count too, whatever hash they were filled by."""
    release_id = _bare_release_id(release_id)
    folder = (folder or '').strip()
    if not release_id:
        return []
    from database.core import get_db_connection
    try:
        conn = get_db_connection()
    except Exception as e:
        logger.debug(f'[Repair] waiting-rows lookup failed for {release_id!r}: {e}')
        return []
    try:
        rows = conn.execute(
            "SELECT id, replaced_files FROM media_items "
            "WHERE replaced_files IS NOT NULL AND (replaced_files LIKE ? OR (? != '' AND instr(replaced_files, ?) > 0))",
            (f'%{release_id}%', folder, json.dumps(folder[:len(_folder_key(folder))])[1:-1]),
        ).fetchall()
    except Exception as e:
        logger.debug(f'[Repair] waiting-rows lookup failed for {release_id!r}: {e}')
        return []
    finally:
        conn.close()
    waiting = []
    for row_id, raw in rows:
        try:
            saved = [f for f in json.loads(raw or '[]') if isinstance(f, dict)]
        except (TypeError, ValueError):
            continue
        for old in saved:
            if folder and plays_from_folder(old, folder, file_name):
                waiting.append(row_id)
                break
            if (_bare_release_id(old.get('filled_by_torrent_id')) != release_id
                    and release_id not in str(old.get('filled_by_magnet') or '').lower()):
                continue
            if file_name and not any(
                    _same_name(old.get(k), file_name)
                    for k in ('filled_by_file', 'original_path_for_symlink', 'location_on_disk',
                              'location_basename')):
                continue
            waiting.append(row_id)
            break
    return waiting


_BTIH = re.compile(r'btih:([0-9a-fA-F]{40})')
_index_lock = threading.Lock()
_index = {'at': 0.0, 'value': None}
_INDEX_TTL = 60


def _job_key(value) -> str:
    """A mount job id as Clyde stores it: no 'nzb:' or debrid 'rd-' style prefix."""
    value = _bare_release_id(value)
    if len(value) > 3 and value[2] == '-' and value[:2].isalpha():
        value = value[3:]  # built-in engine debrid jobs: rd-<id>, tb-<id>, ...
    return value


def clyde_release_index(refresh: bool = False) -> dict:
    """Every release Clyde added or uses, for telling its mount entries apart from
    other apps' on a shared debrid account or mount. Cached for a minute.

    {'ids': NZB job ids and debrid torrent ids, 'hashes': torrent hashes,
     'names': release folder names}; None when the database can't be read.
    """
    now = time.monotonic()
    with _index_lock:
        if not refresh and _index['value'] is not None and now - _index['at'] < _INDEX_TTL:
            return _index['value']
    from database.core import get_db_connection
    ids, hashes, names = set(), set(), set()

    def add_name(value):
        value = str(value or '').strip().lower()
        if value:
            names.add(value)
            # cli_mount names single-file releases without the extension.
            stem, ext = os.path.splitext(value)
            if ext in ('.mkv', '.mp4', '.avi', '.m4v', '.ts', '.wmv', '.mov'):
                names.add(stem)

    def add_row(torrent_id, magnet, folder, *more_names):
        if torrent_id:
            ids.add(_job_key(torrent_id))
        if magnet:
            hashes.update(h.lower() for h in _BTIH.findall(magnet))
        for name in (folder, *more_names):
            add_name(name)

    try:
        conn = get_db_connection()
    except Exception as e:
        logger.warning(f'[Repair] Could not read the library to tell Clyde\'s releases apart: {e}')
        return None
    try:
        # cli_mount's health records carry only the release folder name for healthy
        # and unchecked entries, so every name a release may go by counts too.
        for torrent_id, magnet, folder, title, scraped, original in conn.execute(
                "SELECT filled_by_torrent_id, filled_by_magnet, debrid_folder_name, filled_by_title, "
                "original_scraped_torrent_title, original_path_for_symlink FROM media_items "
                "WHERE filled_by_torrent_id IS NOT NULL OR filled_by_magnet IS NOT NULL "
                "OR debrid_folder_name IS NOT NULL"):
            parent = os.path.basename(os.path.dirname(original)) if original else ''
            add_row(torrent_id, magnet, folder, title, scraped, parent)
        for (raw,) in conn.execute("SELECT replaced_files FROM media_items WHERE replaced_files IS NOT NULL"):
            try:
                for old in json.loads(raw or '[]'):
                    if isinstance(old, dict):
                        add_row(old.get('filled_by_torrent_id'), old.get('filled_by_magnet'),
                                old.get('debrid_folder_name'), old.get('filled_by_title'))
            except (TypeError, ValueError):
                continue
        for sql in ("SELECT torrent_hash FROM torrent_additions", "SELECT info_hash FROM scraper_grabs"):
            try:
                hashes.update(str(h).lower() for (h,) in conn.execute(sql) if h)
            except Exception:
                continue  # a table missing on an older install
    except Exception as e:
        logger.warning(f'[Repair] Could not read the library to tell Clyde\'s releases apart: {e}')
        return None
    finally:
        conn.close()
    ids.discard('')
    value = {'ids': ids, 'hashes': hashes, 'names': names}
    with _index_lock:
        _index.update(at=time.monotonic(), value=value)
    return value


def is_clydes(entry: dict, index: dict = None) -> bool:
    """Whether a mount health entry is one of Clyde's releases. Other apps (Sonarr,
    a second Clyde, a person) can use the same debrid account or mount; their
    entries are left out of scans, counts, the broken list and repairs.

    With no index (database unreadable) everything counts as Clyde's, so nothing
    of Clyde's is hidden; repairs still check ownership again before acting."""
    if not isinstance(entry, dict):
        return False
    if entry.get('cli_debrid_id') or any(
            isinstance(b, dict) and b.get('cli_debrid_id') for b in entry.get('broken_files') or []):
        return True
    index = index if index is not None else clyde_release_index()
    if index is None:
        return True
    for key in ('info_hash', 'hash', 'job_id'):
        value = entry.get(key)
        if value and (_job_key(value) in index['ids'] or _bare_release_id(value) in index['hashes']):
            return True
    for b in entry.get('broken_files') or []:
        if isinstance(b, dict) and b.get('info_hash') and _bare_release_id(b['info_hash']) in index['hashes']:
            return True
    name = (entry.get('entry_name') or entry.get('name') or '').strip().lower()
    return bool(name) and name in index['names']


def only_clydes(entries) -> list:
    """The entries that are Clyde's (see is_clydes)."""
    index = clyde_release_index()
    return [e for e in entries or [] if is_clydes(e, index)]


def added_by_clyde(release_id: str, protocol: str, entry: dict = None) -> bool:
    """Before acting on a broken release: is it Clyde's? Unlike is_clydes, an
    unreadable database counts as not Clyde's here, so nothing is done to it."""
    entry = dict(entry or {})
    if entry.get('cli_debrid_id') or any(
            isinstance(b, dict) and b.get('cli_debrid_id') for b in entry.get('broken_files') or []):
        return True
    index = clyde_release_index(refresh=True)
    if index is None:
        return False
    entry.setdefault('info_hash', release_id)
    return is_clydes(entry, index) or bool(rows_waiting_on(release_id))


def logged_recently(broken_id: str, outcome: str, hours: int = _ONCE_A_DAY,
                    include_cleared: bool = True) -> bool:
    """Whether this outcome was logged for the release in the last `hours`.
    include_cleared=False ignores rows hidden by Clear Log (for deciding whether
    to log again); what repair remembers (a re-add this week) counts them."""
    from database.core import get_db_connection
    since = (datetime.utcnow() - timedelta(hours=hours)).strftime('%Y-%m-%d %H:%M:%S')
    try:
        conn = get_db_connection()
    except Exception:
        return False
    try:
        return conn.execute(
            "SELECT 1 FROM nzb_repair_activity WHERE broken_nzb_id = ? AND outcome = ? "
            "AND created_at >= ?" + ("" if include_cleared else " AND cleared_at IS NULL") + " LIMIT 1",
            (broken_id, outcome, since),
        ).fetchone() is not None
    except Exception:
        return False
    finally:
        conn.close()


def log_once(*, broken_id: str, outcome: str, **fields) -> bool:
    """Log an outcome for a broken release unless the same one was logged in the
    last day. Returns True when a row was written."""
    # A cleared log shows a repeated skip again right away
    if broken_id and logged_recently(broken_id, outcome, include_cleared=False):
        return False
    from database.nzb_repair_activity import log_repair_activity
    log_repair_activity(broken_nzb_id=broken_id, outcome=outcome, **fields)
    return True


def note_waiting_given_up(release_id: str, file_name: str = '', *, broken_id: str, broken_title: str,
                          triggered_by: str, folder: str = '') -> int:
    """For a broken release whose rows were sent back to Wanted and wait for a
    replacement: log (once a day) the ones that gave up and were Blacklisted. Their
    old file stays (nothing better was found), so the release stays "waiting" and
    is otherwise never reported again. Returns how many rows gave up."""
    ids = rows_waiting_on(release_id, file_name, folder)
    if not ids:
        return 0
    from database.core import get_db_connection
    try:
        conn = get_db_connection()
        try:
            rows = [dict(r) for r in conn.execute(
                f"SELECT id, title, type, season_number, episode_number FROM media_items "
                f"WHERE state = 'Blacklisted' AND id IN ({','.join('?' * len(ids))})", ids).fetchall()]
        finally:
            conn.close()
    except Exception as e:
        logger.debug(f'[Repair] given-up lookup failed for {release_id!r}: {e}')
        return 0
    if rows:
        row = rows[0]
        log_once(broken_id=broken_id, outcome='no_replacement', item_id=row['id'], title=row.get('title'),
                 media_type=row.get('type'), season_number=row.get('season_number'),
                 episode_number=row.get('episode_number'), broken_nzb_title=broken_title,
                 replacement_title=(f'{len(rows)} item(s) found no replacement and were blacklisted; '
                                    f'the old file stays'),
                 triggered_by=triggered_by)
    return len(rows)


def _sent_back_before(item_id, info_hash: str) -> bool:
    """Whether a repair already sent this item back off this same torrent."""
    from database.core import get_db_connection
    try:
        conn = get_db_connection()
    except Exception:
        return False
    try:
        return conn.execute(
            "SELECT 1 FROM nzb_repair_activity WHERE item_id = ? AND outcome = 'sent_to_wanted' "
            "AND LOWER(broken_nzb_id) LIKE ? LIMIT 1",
            (item_id, f'%{info_hash.lower()}%'),
        ).fetchone() is not None
    except Exception:
        return False
    finally:
        conn.close()


def _block_release(row: dict, broken_id: str = '') -> None:
    """Keep a broken NZB out of every later search. A torrent only skips the
    broken release on the next scrape (excluded_release_id): a debrid file that
    broke usually comes back once the release is re-cached. When the same item
    breaks on the same torrent a second time, that torrent is blocked too, so a
    later scrape can't pick it again and loop broken -> Wanted -> same torrent.
    broken_id: what the repair is logged under. The mount can hold another torrent
    of the same name than the one the row was filled by; then both are blocked."""
    if protocol_of(row) != 'usenet':
        match = _BTIH.search(row.get('filled_by_magnet') or '')
        on_mount = re.fullmatch(r'debrid:([0-9a-f]{40})', str(broken_id or '').lower())
        hashes = {m.group(1).lower() for m in (match, on_mount) if m}
        if match and any(_sent_back_before(row.get('id'), h) for h in hashes):
            try:
                from database.not_wanted_magnets import add_to_not_wanted
                for torrent in sorted(hashes):
                    add_to_not_wanted(torrent)
                    logger.info(f'[Repair] Torrent {torrent} broke for item {row.get("id")} again; '
                                f'blocked from later searches')
            except Exception as e:
                logger.warning(f'[Repair] Could not block torrent for item {row.get("id")}: {e}')
        return
    url = row.get('filled_by_magnet') or ''
    segment = row.get('nzb_segment_id') or ''
    try:
        from database.not_wanted_magnets import (
            add_to_not_wanted_nzb_guid, add_to_not_wanted_nzb_segment, add_to_not_wanted_urls,
        )
        if url:
            add_to_not_wanted_nzb_guid(url)
            # Backstop for indexer links extract_nzb_guid can't parse.
            add_to_not_wanted_urls(url)
        if segment:
            add_to_not_wanted_nzb_segment(segment)
    except Exception as e:
        logger.warning(f'[Repair] Could not block NZB for item {row.get("id")}: {e}')


def send_broken_to_wanted(rows, *, broken_id: str, broken_title: str, reason: str,
                          triggered_by: str) -> list:
    """Send broken rows back to Wanted to find a different release.

    rows: media_items dicts that play the broken file. Rows not in
    REPAIRABLE_STATES are skipped. Returns the ids moved.
    """
    rows = [r for r in rows or [] if r and r.get('state') in REPAIRABLE_STATES]
    if not rows:
        return []

    for row in rows:
        _block_release(row, broken_id)
        try:
            from database.scraper_grabs import mark_current_grab
            mark_current_grab(row['id'], 'repaired', f'repair: {reason}')
        except Exception:
            pass  # scraper stats are best-effort

    ids = [r['id'] for r in rows]
    from database.core import get_db_connection
    from database.database_writing import move_to_wanted_for_replacement
    from database.state_history import state_change_reason
    conn = get_db_connection()
    try:
        with state_change_reason(f'repair: {reason}'):
            placeholders = ','.join('?' * len(ids))
            moved = move_to_wanted_for_replacement(conn.cursor(), f'id IN ({placeholders})', ids)
            conn.commit()
    finally:
        conn.close()
    if not moved:
        return []

    try:
        from routes.database_routes._common import sync_queues_after_rescrape
        sync_queues_after_rescrape(ids)
    except Exception as e:
        logger.debug(f'[Repair] Queue sync after repair failed: {e}')

    from database.nzb_repair_activity import log_repair_activity
    for row in rows:
        log_repair_activity(
            item_id=row['id'],
            title=row.get('title'),
            media_type=row.get('type'),
            season_number=row.get('season_number'),
            episode_number=row.get('episode_number'),
            broken_nzb_id=broken_id,
            broken_nzb_title=broken_title,
            replacement_title=reason,
            outcome='sent_to_wanted',
            triggered_by=triggered_by,
        )
        logger.info(
            f'[Repair] Item {row["id"]} ({row.get("title")!r}) sent back to Wanted: {reason}. '
            f'Old file stays until a replacement is collected.'
        )
    return ids
