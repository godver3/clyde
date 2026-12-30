"""Fill a row Clyde is still looking for with a file that turned up on its own.

A file added outside Clyde -- uploaded to the debrid account by hand, added
through DMM, or put in the media server's library -- used to be collected as a
new row beside the one still waiting for it. The waiting row was then scraped
and grabbed anyway (a second copy added to the debrid account) and dropped by
move_to_collected's duplicate check. Both places that collect such files (the
mount import in routes/debug_routes/rclone_scan.py and the media server library
sync in database/collected_items.py) take the waiting row over instead.
"""
import json
import os
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

# Rows a found file may fill. Adding/Checking/Pending Uncached/Upgrading are
# left alone: Clyde already has a release on the way for those, and taking the
# row would orphan that grab. Blacklisted and ghostlisted rows were rejected.
ADOPTABLE_STATES = ('Wanted', 'Scraping', 'Sleeping', 'Unreleased')
_STATE_SQL = f"state IN ({','.join('?' * len(ADOPTABLE_STATES))})"
_NOT_GHOST = "(ghostlisted IS NULL OR ghostlisted = 0)"


def _replacing(replaced_files, excluded_release_names, file_path: Optional[str]) -> bool:
    """True if file_path is a file the row is being sent back to replace: one of the
    old files saved in its replaced_files (Replace, a Plex report, Move to Wanted,
    a repair), or the release it just turned down (excluded_release_names).

    Those old files stay in the media server until the replacement lands, so the
    library sync meets them unclaimed: filling the row with one marked it Collected
    on the very file it was replacing, and the replacement was dropped (Plex mode:
    the new release was never scanned in, the old one never removed)."""
    if not file_path:
        return False
    name = os.path.basename(str(file_path))
    try:
        old_files = [f for f in json.loads(replaced_files or '[]') if isinstance(f, dict)]
    except (TypeError, ValueError):
        old_files = []
    for old in old_files:
        for key in ('location_on_disk', 'original_path_for_symlink', 'filled_by_file', 'location_basename'):
            value = old.get(key)
            if value and (os.path.basename(str(value)) == name
                          or os.path.normpath(str(value)) == os.path.normpath(str(file_path))):
                return True
    try:
        excluded = json.loads(excluded_release_names or '[]')
    except (TypeError, ValueError):
        excluded = []
    if excluded:
        from utilities.release_names import any_same_release
        folder = os.path.basename(os.path.dirname(str(file_path)))
        if any_same_release(excluded, [name, folder]):
            return True
    return False


def find_waiting_row(conn, imdb_id: Optional[str], tmdb_id: Optional[str], item_type: Optional[str],
                     season_number=None, episode_number=None,
                     version: Optional[str] = None, file_path: Optional[str] = None) -> Optional[Tuple[int, str]]:
    """(id, version) of the waiting row this file fills, or None.

    Same imdb (else tmdb) id, type and season/episode, and the same version once
    the reverse parser's '*' markers are stripped. A file whose version the
    parser could not place (it falls back to the default, marked '**') takes the
    only waiting row when there is exactly one. A row never takes a file it is
    being sent back to replace (file_path: the found file, see _replacing).
    """
    id_col, id_val = ('imdb_id', imdb_id) if imdb_id else ('tmdb_id', tmdb_id)
    if not id_val or item_type not in ('movie', 'episode'):
        return None
    where = [f"{id_col} = ?", "type = ?", _STATE_SQL, _NOT_GHOST]
    params = [id_val, item_type, *ADOPTABLE_STATES]
    if item_type == 'episode':
        if season_number is None or episode_number is None:
            return None
        where += ["season_number = ?", "episode_number = ?"]
        params += [season_number, episode_number]
    rows = conn.execute(f"SELECT id, version, replaced_files, excluded_release_names FROM media_items "
                        f"WHERE {' AND '.join(where)} ORDER BY id", params).fetchall()
    rows = [r for r in rows if not _replacing(r[2], r[3], file_path)]
    if not rows:
        return None
    version = str(version or '')
    clean = version.rstrip('*')
    for row in rows:
        if (row[1] or '').rstrip('*') == clean:
            return row[0], row[1]
    if version.endswith('**') and len(rows) == 1:
        return rows[0][0], rows[0][1]
    return None


def row_replacing_file(conn, imdb_id: Optional[str], tmdb_id: Optional[str], item_type: Optional[str],
                       season_number=None, episode_number=None,
                       file_path: Optional[str] = None) -> Optional[int]:
    """Id of a row being sent back to replace file_path (see _replacing), or None.

    The file still sits in the media server (it keeps playing until the
    replacement lands) and is removed by the row's cleanup then: whoever meets
    it meanwhile must leave it alone, neither fill a row with it nor collect it
    as a new one (a second copy beside the replacement)."""
    id_col, id_val = ('imdb_id', imdb_id) if imdb_id else ('tmdb_id', tmdb_id)
    if not id_val or not file_path or item_type not in ('movie', 'episode'):
        return None
    where = [f"{id_col} = ?", "type = ?",
             "((replaced_files IS NOT NULL AND replaced_files NOT IN ('', '[]')) "
             "OR (excluded_release_names IS NOT NULL AND excluded_release_names NOT IN ('', '[]')))"]
    params = [id_val, item_type]
    if item_type == 'episode':
        if season_number is None or episode_number is None:
            return None
        where += ["season_number = ?", "episode_number = ?"]
        params += [season_number, episode_number]
    for row in conn.execute(f"SELECT id, replaced_files, excluded_release_names FROM media_items "
                            f"WHERE {' AND '.join(where)} ORDER BY id", params).fetchall():
        if _replacing(row[1], row[2], file_path):
            return row[0]
    return None


def adopt_waiting_row(conn, row_id: int, fields: Dict[str, Any]) -> bool:
    """Mark the waiting row Collected with the found file's fields. Does not
    commit. False when the row left the adoptable states in the meantime (a
    scrape moved it on), so the caller collects the file as before.

    ``fields`` holds the file's columns (location_on_disk, filled_by_file, ...);
    None values are skipped. collected_at defaults to now and
    original_collected_at is only filled in, never overwritten."""
    now = datetime.now()
    sets = {k: v for k, v in fields.items() if v is not None
            and k not in ('state', 'original_collected_at', 'last_updated')}
    sets.setdefault('collected_at', now)
    assignments = ["state = 'Collected'"] + [f"{k} = ?" for k in sets]
    assignments += ["original_collected_at = COALESCE(original_collected_at, ?)", "last_updated = ?"]
    values = list(sets.values()) + [sets['collected_at'], now, row_id, *ADOPTABLE_STATES]
    cur = conn.execute(f"UPDATE media_items SET {', '.join(assignments)} "
                       f"WHERE id = ? AND {_STATE_SQL} AND {_NOT_GHOST}", values)
    return cur.rowcount == 1
