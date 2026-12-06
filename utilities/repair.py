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


def rows_waiting_on(release_id: str, file_name: str = '') -> list:
    """Ids of rows already sent back to Wanted off this release that are still
    waiting for a replacement (the release is in their replaced_files). The
    mount keeps reporting a broken release until the replacement's cleanup
    removes it; those reports need nothing more. With file_name, only rows that
    played that file count, so another broken file of the same pack is still
    repaired."""
    release_id = _bare_release_id(release_id)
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
            "WHERE replaced_files IS NOT NULL AND replaced_files LIKE ?",
            (f'%{release_id}%',),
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


def added_by_clyde(release_id: str, protocol: str, entry: dict = None) -> bool:
    """Whether a broken mount entry is one of Clyde's. Other apps (Sonarr, a second
    Clyde, a person) can use the same debrid account or mount; their releases are
    never re-added, sent back or deleted here, only listed.

    Clyde's when: the mount registered it to a Clyde item (cli_debrid_id), a
    library item in any state uses or used it, an item waits on it, or Clyde's
    own addition history or grab log has its hash. Unknown on a lookup error,
    which counts as not Clyde's: nothing is done to it.
    """
    entry = entry or {}
    if entry.get('cli_debrid_id') or any(
            isinstance(b, dict) and b.get('cli_debrid_id') for b in entry.get('broken_files') or []):
        return True
    release_id = _bare_release_id(release_id)
    if not release_id:
        return False
    from database.core import get_db_connection
    try:
        conn = get_db_connection()
    except Exception:
        return False
    try:
        if protocol == 'usenet':
            used = conn.execute(
                "SELECT 1 FROM media_items WHERE filled_by_torrent_id = ? LIMIT 1", (f'nzb:{release_id}',),
            ).fetchone()
            if used:
                return True
        else:
            checks = (
                ("SELECT 1 FROM media_items WHERE INSTR(LOWER(COALESCE(filled_by_magnet, '')), ?) > 0 LIMIT 1",),
                ("SELECT 1 FROM torrent_additions WHERE LOWER(torrent_hash) = ? LIMIT 1",),
                ("SELECT 1 FROM scraper_grabs WHERE LOWER(info_hash) = ? LIMIT 1",),
            )
            for (sql,) in checks:
                try:
                    if conn.execute(sql, (release_id,)).fetchone():
                        return True
                except Exception:
                    continue  # a table missing on an older install
    except Exception as e:
        logger.debug(f'[Repair] ownership lookup failed for {release_id!r}: {e}')
        return False
    finally:
        conn.close()
    return bool(rows_waiting_on(release_id))


def logged_recently(broken_id: str, outcome: str, hours: int = _ONCE_A_DAY) -> bool:
    from database.core import get_db_connection
    since = (datetime.utcnow() - timedelta(hours=hours)).strftime('%Y-%m-%d %H:%M:%S')
    try:
        conn = get_db_connection()
    except Exception:
        return False
    try:
        return conn.execute(
            "SELECT 1 FROM nzb_repair_activity WHERE broken_nzb_id = ? AND outcome = ? "
            "AND created_at >= ? LIMIT 1",
            (broken_id, outcome, since),
        ).fetchone() is not None
    except Exception:
        return False
    finally:
        conn.close()


def log_once(*, broken_id: str, outcome: str, **fields) -> bool:
    """Log an outcome for a broken release unless the same one was logged in the
    last day. Returns True when a row was written."""
    if broken_id and logged_recently(broken_id, outcome):
        return False
    from database.nzb_repair_activity import log_repair_activity
    log_repair_activity(broken_nzb_id=broken_id, outcome=outcome, **fields)
    return True


def _block_release(row: dict) -> None:
    """Keep a broken NZB out of every later search. Torrents only skip the broken
    release on the next scrape (excluded_release_id): a debrid file that broke
    usually comes back once the release is re-cached."""
    if protocol_of(row) != 'usenet':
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
        _block_release(row)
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
