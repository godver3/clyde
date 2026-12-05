"""Fill a row Clyde is still looking for with a file that turned up on its own.

A file added outside Clyde -- uploaded to the debrid account by hand, added
through DMM, or put in the media server's library -- used to be collected as a
new row beside the one still waiting for it. The waiting row was then scraped
and grabbed anyway (a second copy added to the debrid account) and dropped by
move_to_collected's duplicate check. Both places that collect such files (the
mount import in routes/debug_routes/rclone_scan.py and the media server library
sync in database/collected_items.py) take the waiting row over instead.
"""
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

# Rows a found file may fill. Adding/Checking/Pending Uncached/Upgrading are
# left alone: Clyde already has a release on the way for those, and taking the
# row would orphan that grab. Blacklisted and ghostlisted rows were rejected.
ADOPTABLE_STATES = ('Wanted', 'Scraping', 'Sleeping', 'Unreleased')
_STATE_SQL = f"state IN ({','.join('?' * len(ADOPTABLE_STATES))})"
_NOT_GHOST = "(ghostlisted IS NULL OR ghostlisted = 0)"


def find_waiting_row(conn, imdb_id: Optional[str], tmdb_id: Optional[str], item_type: Optional[str],
                     season_number=None, episode_number=None,
                     version: Optional[str] = None) -> Optional[Tuple[int, str]]:
    """(id, version) of the waiting row this file fills, or None.

    Same imdb (else tmdb) id, type and season/episode, and the same version once
    the reverse parser's '*' markers are stripped. A file whose version the
    parser could not place (it falls back to the default, marked '**') takes the
    only waiting row when there is exactly one.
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
    rows = conn.execute(f"SELECT id, version FROM media_items WHERE {' AND '.join(where)} ORDER BY id",
                        params).fetchall()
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
