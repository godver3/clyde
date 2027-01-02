"""
Debrid (RealDebrid torrent) Health & Repair Engine

Handles health monitoring and repair of broken RealDebrid torrent entries
tracked via cli_mount's /api/repair/health endpoint (protocol=torrent).

Repair workflow:
  1. Fetch broken torrent entries from the mount's /api/repair/health
     (protocol=torrent, status=broken)
  2. failure_reason == 'missing_provider_link': re-add the same torrent to the
     debrid once (REINSERT_ONCE_DAYS). If it breaks again, every item on it goes
     back. 'hoster_unavailable': the same one re-add first, but only for files a
     library item plays; if it breaks again, only those items go back.
  3. Otherwise send only the flagged file's item back to Wanted
     (utilities.repair.send_broken_to_wanted). The torrent, symlink and
     media-server entry stay until a replacement is collected.
  4. Log outcomes to nzb_repair_activity with broken_nzb_id='debrid:{hash}'
"""

import logging
import os
import re
import threading as _threading
import time

from utilities.repair import (
    added_by_clyde, log_once, logged_recently, note_waiting_given_up, only_clydes, plays_from_folder,
    rows_waiting_on, send_broken_to_wanted,
)

# A torrent is re-added to the debrid once; if it breaks again within this many
# days, its items go back to Wanted instead (one torrent was re-added 1,157
# times in two months before this limit).
REINSERT_ONCE_DAYS = 7
# Broken files whose items get one re-add of the same torrent before going to Wanted.
READD_FIRST_REASONS = {'hoster_unavailable'}

logger = logging.getLogger(__name__)

_FULL_HASH_RE = re.compile(r'[0-9a-fA-F]{40}')

# Module-level lock — prevents concurrent debrid repair runs
_repair_lock = _threading.Lock()


# ---------------------------------------------------------------------------
# cli_mount client helpers
# ---------------------------------------------------------------------------


def _dcy_cfg():
    from utilities.settings import get_setting
    url = get_setting('Usenet Provider', 'url', default='').rstrip('/')
    token = get_setting('Usenet Provider', 'api_token', default='')
    return url, token


def _backend_enabled() -> bool:
    """The usenet backend whose mount holds the debrid torrents is set up:
    cli_mount (its URL) or the built-in mount (which mirrors the accounts)."""
    try:
        return bool(_client().is_enabled())
    except Exception:
        return False


def _client():
    """The client of the mount that holds the debrid torrents: the built-in
    mount when it mirrors the debrid accounts (also when it runs for debrid
    alone), else the active usenet client (cli_mount's /api/repair/*; other
    backends answer with empty no-ops)."""
    try:
        from utilities import mount_debrid
        from utilities.settings import get_setting
        if mount_debrid.engine_holds_debrid(get_setting):
            from usenet.builtin_client import BuiltinClient
            c = BuiltinClient()
            c.enabled = True  # usenet may be off or another backend: debrid still lives here
            return c
    except Exception as exc:
        logger.debug(f'[DebridRepair] built-in mount check failed: {exc}')
    from usenet import get_usenet_client
    return get_usenet_client()


def _strip_media_ext(name: str) -> str:
    """Mount folders have no extension; health entry names sometimes do."""
    for ext in ('.mkv', '.mp4', '.avi', '.mov', '.ts', '.m2ts'):
        if name.lower().endswith(ext):
            return name[:-len(ext)]
    return name


def _ghost_names(client, entries) -> set:
    """Entry names of the missing-link entries whose folder isn't on the mount."""
    names = {(e.get('entry_name') or '').strip() for e in entries
             if e.get('failure_reason') == 'missing_provider_link'}
    names.discard('')
    if not names:
        return set()
    gone = client.missing_mount_torrents({_strip_media_ext(n) for n in names})
    return {n for n in names if _strip_media_ext(n) in gone}


# ---------------------------------------------------------------------------
# Provider health API (torrent protocol only)
# ---------------------------------------------------------------------------

def fetch_broken_items() -> list:
    """Return broken torrent-protocol entries from cli_mount /api/repair/health.
    Each entry is tagged with is_ghost=True if its folder does not exist in the mount."""
    try:
        if not _backend_enabled():
            return []
        client = _client()
        # Broken records only: listing every job takes seconds on a large mount.
        entries = client.list_repair_health(timeout=60, status='broken')
        if entries is None:
            return []
        # Other apps' torrents on the same debrid account are never Clyde's to repair.
        broken_torrent = only_clydes([
            e for e in entries
            if (e.get('status') or '').lower() == 'broken'
            and (e.get('protocol') or '').lower() == 'torrent'
        ])

        # Tag ghosts: missing-link entries whose folder is gone from the mount.
        try:
            ghosts = _ghost_names(client, broken_torrent)
        except Exception as e:
            logger.debug(f'[DebridRepair] ghost check failed: {e}')
            ghosts = set()
        for e in broken_torrent:
            e['is_ghost'] = (e.get('entry_name') or '').strip() in ghosts

        logger.info(f'[DebridRepair] fetch_broken_items: {len(broken_torrent)} broken torrent entries')
        return broken_torrent
    except Exception as e:
        logger.error(f'[DebridRepair] fetch_broken_items error: {e}')
        return []


def get_health_summary():
    """Health-state counts for Clyde's torrent entries (unchecked ones as unknown);
    None when the mount didn't answer."""
    try:
        if not _backend_enabled():
            return {}
        from usenet.repair_engine import health_listing
        entries = health_listing(_client())
        if entries is None:
            return None
        counts: dict = {}
        # Clyde's torrents only: other apps' on the same account aren't counted.
        for e in only_clydes(entries):
            if (e.get('protocol') or '').lower() != 'torrent':
                continue
            st = (e.get('status') or 'unknown').lower()
            counts[st] = counts.get(st, 0) + 1
        return counts
    except Exception as e:
        logger.debug(f'[DebridRepair] get_health_summary error: {e}')
        return None

# ---------------------------------------------------------------------------
# DB lookup — same strategies as usenet repair_engine lines 291-380
# ---------------------------------------------------------------------------

# Sentinel returned by _find_db_items_by_entry_name when a fuzzy strategy matched
# multiple rows that could not be disambiguated. Callers MUST check for this
# explicitly and treat it as "skip this entry" — NOT as "no DB item / orphan".
# Falling through to orphan-delete logic on this result would delete a cli_mount
# entry that a live (but unidentified) row still depends on.
AMBIGUOUS = object()


def _disambiguate_by_hash(rows: list, info_hash: str):
    """
    When a fuzzy match strategy returns multiple rows (e.g. two versions of the
    same movie), narrow to the row(s) whose filled_by_magnet actually contains
    info_hash. If that still doesn't resolve to a single row — including when
    info_hash itself is unknown, in which case there is no way to disambiguate
    at all — return the AMBIGUOUS sentinel rather than an empty list or all rows
    unfiltered. Acting on the wrong version's row (or returning every row for the
    caller to pick db_items[0] from) can delete another live version's file.
    """
    if len(rows) <= 1:
        return rows
    if not info_hash:
        # No hash to correlate against — genuinely can't tell these rows apart.
        return AMBIGUOUS
    _hash_lower = info_hash.lower()
    _matched = [r for r in rows if _hash_lower in (r.get('filled_by_magnet') or '').lower()]
    if len(_matched) == 1:
        return _matched
    if not _matched:
        # None of the fuzzy-matched rows correlate to this hash — ambiguous, refuse to guess.
        return AMBIGUOUS
    # Multiple rows share this hash (e.g. legitimate season-pack siblings) — fine to
    # return them all; callers that need one pick db_items[0] deliberately for that case.
    return _matched


def _find_db_items_by_entry_name(entry_name: str, info_hash: str = ''):
    """
    Find all DB items whose files belong to this cli_mount entry.
    Falls through multiple strategies from most to least precise.
    Mirrors usenet repair_engine._find_db_items_by_entry_name exactly.

    info_hash (optional): when a fuzzy strategy (4 or 6) returns more than one
    row — e.g. two versions of the same movie/episode sharing an imdb_id — this
    is used to disambiguate via filled_by_magnet rather than picking arbitrarily.

    Returns a list (possibly empty = genuinely not found), OR the AMBIGUOUS
    sentinel if a fuzzy strategy matched multiple rows it couldn't tell apart.
    Callers MUST check for AMBIGUOUS explicitly and skip the entry — treating it
    as an empty list would trigger orphan-delete logic and destroy a file a live
    row still needs.
    """
    if not entry_name:
        return []
    try:
        from database.core import get_db_connection
        conn = get_db_connection()
        _LIVE = "('Collected','Checking','Upgrading')"
        try:
            # Strategy 1: Exact debrid_folder_name match
            rows = conn.execute(
                f"SELECT * FROM media_items WHERE debrid_folder_name = ? AND state IN {_LIVE}",
                (entry_name,),
            ).fetchall()
            if rows:
                return [dict(r) for r in rows]

            # Strategy 2: filled_by_file without extension equals entry_name
            rows = conn.execute(
                f"""SELECT * FROM media_items
                   WHERE REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(
                       filled_by_file,'.mkv',''),'.mp4',''),'.avi',''),'.m4v',''),'.ts','') = ?
                   AND state IN {_LIVE}""",
                (entry_name,),
            ).fetchall()
            if rows:
                return [dict(r) for r in rows]

            # Strategy 3: location_on_disk path contains entry_name as directory component
            rows = conn.execute(
                f"SELECT * FROM media_items WHERE location_on_disk LIKE ? AND state IN {_LIVE}",
                (f'%/{entry_name}/%',),
            ).fetchall()
            if rows:
                return [dict(r) for r in rows]

            # Strategy 4: IMDB ID + episode number from entry_name pattern.
            # These match on imdb_id (+ S/E for episodes) only — if two versions
            # (e.g. 1080p/4k) are both live, this can return both rows. Disambiguate
            # via info_hash correlation rather than acting on an arbitrary one.
            imdb_match = re.search(r'\{imdb-(tt\d+)\}', entry_name)
            ep_match = re.search(r'[Ss](\d{1,2})[Ee](\d{1,2})', entry_name)
            if imdb_match and ep_match:
                imdb_id = imdb_match.group(1)
                season_num = int(ep_match.group(1))
                ep_num = int(ep_match.group(2))
                rows = conn.execute(
                    f"""SELECT * FROM media_items
                       WHERE imdb_id = ? AND season_number = ? AND episode_number = ?
                       AND state IN {_LIVE}""",
                    (imdb_id, season_num, ep_num),
                ).fetchall()
                if rows:
                    return _disambiguate_by_hash([dict(r) for r in rows], info_hash)
            elif imdb_match and not ep_match:
                imdb_id = imdb_match.group(1)
                rows = conn.execute(
                    f"SELECT * FROM media_items WHERE imdb_id = ? AND type = 'movie' AND state IN {_LIVE}",
                    (imdb_id,),
                ).fetchall()
                if rows:
                    return _disambiguate_by_hash([dict(r) for r in rows], info_hash)

            # Strategy 5: original_scraped_torrent_title match
            rows = conn.execute(
                f"SELECT * FROM media_items WHERE original_scraped_torrent_title = ? AND state IN {_LIVE}",
                (entry_name,),
            ).fetchall()
            if rows:
                return [dict(r) for r in rows]

            # Strategy 6: Episode SxxExx + title prefix (last resort)
            if ep_match and not imdb_match:
                season_num = int(ep_match.group(1))
                ep_num = int(ep_match.group(2))
                raw_title = entry_name[:ep_match.start()].replace('.', ' ').replace('_', ' ').strip()
                title_prefix = ' '.join(raw_title.split()[:3])
                if title_prefix:
                    rows = conn.execute(
                        f"""SELECT * FROM media_items
                           WHERE title LIKE ? AND season_number = ? AND episode_number = ?
                           AND state IN {_LIVE}""",
                        (title_prefix + '%', season_num, ep_num),
                    ).fetchall()
                    if rows:
                        return _disambiguate_by_hash([dict(r) for r in rows], info_hash)

            return []
        except Exception as e:
            logger.debug(f'[DebridRepair] DB entry lookup error for {entry_name!r}: {e}')
            return []
        finally:
            conn.close()
    except Exception as e:
        logger.debug(f'[DebridRepair] DB connection error: {e}')
        return []


def _rows_in_folder(conn, entry_name: str) -> list:
    """Live torrent rows whose file is in this folder on the mount, by its path."""
    name = _strip_media_ext((entry_name or '').strip())
    if not name:
        return []
    pattern = '%/' + name.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
    rows = conn.execute(
        f"SELECT * FROM media_items WHERE state IN {_LIVE_STATES!r} "
        "AND (original_path_for_symlink LIKE ? ESCAPE '\\' OR location_on_disk LIKE ? ESCAPE '\\')",
        (pattern, pattern),
    ).fetchall()
    return [r for r in map(dict, rows) if plays_from_folder(r, name)]


def library_rows(entry_name: str, info_hash: str = ''):
    """_find_db_items_by_entry_name plus the rows whose file is in the entry's folder
    on the mount. Those are sure, so they also settle an AMBIGUOUS match."""
    found = _find_db_items_by_entry_name(entry_name, info_hash)
    try:
        from database.core import get_db_connection
        conn = get_db_connection()
        try:
            in_folder = _rows_in_folder(conn, entry_name)
        finally:
            conn.close()
    except Exception as e:
        logger.debug(f'[DebridRepair] folder lookup failed for {entry_name!r}: {e}')
        return found
    if found is AMBIGUOUS:
        return in_folder or AMBIGUOUS
    have = {r.get('id') for r in found or []}
    return list(found or []) + [r for r in in_folder if r.get('id') not in have]


# ---------------------------------------------------------------------------
# cli_mount delete (torrent entries use DELETE /api/browse/torrents/{hash})
# ---------------------------------------------------------------------------

def _delete_from_climount(info_hash: str, entry_name: str = '') -> bool:
    """Delete a torrent entry from cli_mount via DELETE /api/browse/torrents/{hash}."""
    if not info_hash:
        logger.warning(f'[DebridRepair] _delete_from_climount: no hash for {entry_name!r}')
        return False
    try:
        if not _backend_enabled():
            return False
        status = _client().delete_mount_torrent(info_hash)
        if status in (200, 204):
            logger.info(f'[DebridRepair] Deleted torrent {info_hash} from cli_mount')
            return True
        if status == 404:
            logger.info(f'[DebridRepair] Torrent {info_hash} already gone from cli_mount (404)')
            return True
        logger.warning(f'[DebridRepair] delete torrent {info_hash} returned HTTP {status}')
        return False
    except Exception as e:
        logger.warning(f'[DebridRepair] _delete_from_climount error for {info_hash!r}: {e}')
        return False


# ---------------------------------------------------------------------------
# Ghost health record cleanup
# ---------------------------------------------------------------------------

def delete_ghost_health_records() -> dict:
    """Delete cli_mount health records for ghost entries.

    A ghost is a broken (missing_provider_link) torrent entry whose folder does NOT
    exist in the mount (see _ghost_names).

    Returns dict: {deleted, skipped, errors}
    """
    if not _backend_enabled():
        return {'deleted': 0, 'skipped': 0, 'errors': 0}
    client = _client()

    # Fetch all broken missing_provider_link torrent entries from health API
    try:
        all_entries = client.list_repair_health(timeout=60, status='broken')
        if all_entries is None:
            logger.warning('[DebridRepair] ghost cleanup: health API call failed')
            return {'deleted': 0, 'skipped': 0, 'errors': 0}
    except Exception as e:
        logger.warning(f'[DebridRepair] ghost cleanup: failed to fetch health: {e}')
        return {'deleted': 0, 'skipped': 0, 'errors': 0}

    broken = [
        e for e in all_entries
        if (e.get('protocol') or '').lower() == 'torrent'
        and e.get('status') == 'broken'
        and e.get('failure_reason') == 'missing_provider_link'
    ]

    if not broken:
        return {'deleted': 0, 'skipped': 0, 'errors': 0}

    try:
        ghosts = _ghost_names(client, broken)
    except Exception as e:
        logger.warning(f'[DebridRepair] ghost cleanup: failed to check the mount: {e}')
        return {'deleted': 0, 'skipped': 0, 'errors': 0}

    deleted = skipped = errors = 0
    for entry in broken:
        name = (entry.get('entry_name') or '').strip()
        if not name:
            continue
        if name not in ghosts:
            logger.debug(f'[DebridRepair] ghost cleanup: in mount, skipping {name!r}')
            skipped += 1
            continue
        # Not in mount → ghost. Delete only the health record.
        try:
            status = client.delete_repair_health(name)
            if status == 200:
                deleted += 1
                logger.info(f'[DebridRepair] Deleted ghost health record: {name!r}')
            else:
                logger.warning(f'[DebridRepair] Failed to delete ghost health record {name!r}: HTTP {status}')
                errors += 1
        except Exception as e:
            logger.warning(f'[DebridRepair] Error deleting ghost health record {name!r}: {e}')
            errors += 1

    logger.info(f'[DebridRepair] Ghost cleanup: deleted={deleted}, skipped={skipped}, errors={errors}')
    return {'deleted': deleted, 'skipped': skipped, 'errors': errors}


# ---------------------------------------------------------------------------
# Entry names
# ---------------------------------------------------------------------------

_EPISODE_MARKER_RE = re.compile(r"[Ss]\d{1,2}[\s._-]*[Ee](?:[Pp]\s*)?\d{1,3}")


def _entry_is_episode(entry_name: str) -> bool:
    """True if a cli_mount entry name carries an episode marker."""
    return bool(entry_name and _EPISODE_MARKER_RE.search(entry_name))


# ---------------------------------------------------------------------------
# Re-insert (trigger cli_mount link re-check)
# ---------------------------------------------------------------------------

def _is_orphan_entry(db_item: dict, info_hash: str) -> bool:
    """
    Return True if the DB item is already collected via a DIFFERENT provider than
    the broken debrid entry. This means CLI has already moved on (e.g. replaced the
    old RD torrent with an NZB) — the cli_mount entry is an orphan.
    We should delete it from cli_mount but NOT touch the DB item.
    """
    if not db_item or not info_hash:
        return False
    state = db_item.get('state', '')
    if state not in ('Collected',):
        return False
    existing_id = db_item.get('filled_by_torrent_id') or ''
    # The broken entry's hash won't appear as-is in filled_by_torrent_id
    # (which stores the RD internal ID like 'I2SICZQ4GPKZK', not the infohash).
    # An orphan is detected when the existing provider is NZB (starts with 'nzb:')
    # or is a completely different torrent ID with no relation to info_hash.
    if existing_id.startswith('nzb:'):
        return True
    # If filled_by_file points to a completely different release name than entry_name,
    # it's also an orphan — but checking that is complex so NZB check covers main case.
    return False


def _not_clydes(entry_name: str, info_hash: str, broken_files) -> dict:
    """A broken torrent Clyde never added (another app on the same account): list it, touch nothing."""
    if added_by_clyde(info_hash, 'debrid', {'entry_name': entry_name, 'broken_files': broken_files or []}):
        return None
    logger.info(f'[DebridRepair] {entry_name!r} was not added by Clyde — leaving it alone')
    log_once(broken_id=f'debrid:{info_hash}' if info_hash else entry_name, outcome='not_clyde',
             broken_nzb_title=entry_name, triggered_by='debrid_repair')
    return {'outcome': 'not_clyde', 'message': 'Not added by Clyde (another app uses this torrent); left alone'}


def reinsert_entry(entry_name: str, info_hash: str, force: bool = False, broken_files=None) -> dict:
    """
    Only once per REINSERT_ONCE_DAYS unless force (a manual click): a torrent
    re-added already goes to replace_entry instead.

    Re-insert a broken torrent directly to the enabled debrid provider.
    After re-insertion triggers immediate cli_mount sync via the new /sync endpoint.

    Orphan detection: if the DB item is already Collected via a different provider
    (e.g. NZB replaced this RD torrent), just delete the orphan from cli_mount
    and do NOT touch the DB item or reset to Wanted.
    """
    other = _not_clydes(entry_name, info_hash, broken_files)
    if other:
        return other
    if not force and info_hash and logged_recently(f'debrid:{info_hash}', 'reinserted',
                                                   hours=REINSERT_ONCE_DAYS * 24):
        if logged_recently(f'debrid:{info_hash}', 'reinserted', hours=1):
            # The mount rechecks a re-added torrent within minutes; until then its
            # old broken record is still listed.
            return {'outcome': 'waiting', 'message': 'Re-added within the hour; waiting for the mount to recheck it'}
        logger.info(f'[DebridRepair] {entry_name!r} was re-added already and broke again — sending it back to Wanted')
        return replace_entry(entry_name, info_hash, broken_files=broken_files, whole_torrent=True)
    try:
        from database.nzb_repair_activity import log_repair_activity

        db_items = library_rows(entry_name, info_hash)
        if db_items is AMBIGUOUS:
            logger.warning(f'[DebridRepair] reinsert_entry {entry_name!r}: ambiguous multi-version match, skipping without deleting')
            log_once(
                broken_id=f'debrid:{info_hash}', outcome='ambiguous',
                broken_nzb_title=entry_name, triggered_by='debrid_repair',
            )
            return {'outcome': 'ambiguous', 'message': 'Multiple versions ambiguously match — refusing to guess which to repair'}
        # One replaced episode must not decide the fate of the rest of a pack.
        # Only treat the torrent as an orphan when every matched row has moved on.
        if db_items and all(_is_orphan_entry(i, info_hash) for i in db_items):
            deleted = _delete_torrent_if_unshared(
                info_hash, entry_name, {i.get('id') for i in db_items},
            )
            if deleted:
                db_item = db_items[0]
                logger.info(f'[DebridRepair] reinsert_entry {entry_name!r}: orphan detected '
                            f'(DB item already collected via {db_item.get("filled_by_torrent_id")!r}), '
                            f'deleted from cli_mount')
                log_repair_activity(
                    item_id=db_item.get('id'),
                    title=db_item.get('title'),
                    media_type=db_item.get('type'),
                    season_number=db_item.get('season_number'),
                    episode_number=db_item.get('episode_number'),
                    broken_nzb_id=f'debrid:{info_hash}',
                    broken_nzb_title=entry_name,
                    outcome='orphan_removed',
                    triggered_by='debrid_repair',
                )
                return {'outcome': 'orphan_removed', 'message': 'Orphan entry removed from cli_mount'}
            logger.info(
                f'[DebridRepair] reinsert_entry {entry_name!r}: matched rows already moved on, '
                f'but other items still use this torrent — reinserting by hash'
            )
            db_items = []
        elif not db_items and not force and _torrent_sibling_count(info_hash, entry_name, set()) == 0:
            # One of Clyde's torrents no library item plays or waits on: re-adding it
            # would only put an unused torrent back on the account every week. Left
            # on the mount and listed, as replace_entry does (Repair Manager offers Delete).
            log_once(broken_id=f'debrid:{info_hash}', outcome='not_found',
                     broken_nzb_title=entry_name, triggered_by='debrid_repair')
            return {'outcome': 'not_found', 'message': f'No library item uses {entry_name!r}; left on the mount'}

        # Only the broken files' rows are read, not every episode of a pack.
        names = [n for b in broken_files or [] if isinstance(b, dict)
                 for n in (b.get('file_name') or b.get('name'),) if n]
        if names:
            rows = [r for r in db_items if any(plays_from_folder(r, entry_name, n) for n in names)]
            plays = bool(rows) and all(_playing_another_torrent([r], info_hash, fresh=force) for r in rows)
        else:
            # The mount flagged the whole torrent (its bad flag names no files). When every
            # row in the folder is another torrent's, one that plays shows the flag is old.
            rows = [r for r in db_items if plays_from_folder(r, entry_name)]
            plays = (not any(_magnet_allows(r.get('filled_by_magnet'), info_hash) for r in rows)
                     and any(_playing_another_torrent([r], info_hash, fresh=force) for r in rows[:3]))
        if plays:
            return _left_playing(entry_name, info_hash, rows)
        db_item = next((i for i in db_items if not _is_orphan_entry(i, info_hash)), {})
        return _readd_torrent(entry_name, info_hash, db_item)
    except Exception as e:
        logger.error(f'[DebridRepair] reinsert_entry error for {entry_name!r}: {e}')
        return {'outcome': 'error', 'message': str(e)}


def _readd_torrent(entry_name: str, info_hash: str, db_item: dict) -> dict:
    """Add the same torrent to the debrid account again and resync the mount. Nothing
    in the library changes: every episode on the torrent gets its files back."""
    try:
        from database.nzb_repair_activity import log_repair_activity
        db_item = db_item or {}

        # Re-add to the enabled debrid provider directly
        from debrid import get_debrid_provider
        provider = get_debrid_provider()
        if not provider:
            return {'outcome': 'error', 'message': 'No debrid provider configured'}

        # Prefer a row that still belongs to this torrent. An orphan row's magnet
        # is the replacement source, not the pack we are trying to restore.
        magnet = db_item.get('filled_by_magnet') or ''
        # A row found by its path can be filled by another torrent of the same name.
        # The broken one is re-added: the mount is synced under its hash.
        other_torrent = _FULL_HASH_RE.fullmatch(info_hash or '') and not _magnet_allows(magnet, info_hash)
        if info_hash and (not magnet or other_torrent):
            magnet = f'magnet:?xt=urn:btih:{info_hash}'
        if not magnet:
            # No magnet and no DB entry — this is an orphan with no way to re-insert.
            # Delete from cli_mount only when nothing else still references it.
            deleted = _delete_torrent_if_unshared(info_hash, entry_name, set())
            if deleted:
                logger.info(f'[DebridRepair] reinsert_entry {entry_name!r}: no magnet/DB entry, deleted orphan from cli_mount')
            else:
                logger.info(f'[DebridRepair] reinsert_entry {entry_name!r}: no magnet, torrent kept for siblings')
            log_repair_activity(
                broken_nzb_id=f'debrid:{info_hash}',
                broken_nzb_title=entry_name,
                outcome='orphan_removed' if deleted else 'kept_shared',
                triggered_by='debrid_repair',
            )
            if deleted:
                return {'outcome': 'orphan_removed', 'message': 'No magnet available — orphan deleted from cli_mount'}
            return {'outcome': 'kept_shared', 'message': 'No magnet available — torrent kept because other items still use it'}

        try:
            new_id = provider.add_torrent(magnet)
        except Exception as add_err:
            err_str = str(add_err)
            if '429' in err_str:
                # RD rate-limited — back off and retry once
                logger.warning(f'[DebridRepair] RD rate limited for {entry_name!r}, retrying after 30s')
                time.sleep(30)
                new_id = provider.add_torrent(magnet)
            else:
                raise
        # None means "already exists on RD" — still trigger sync, treat as success
        already_existed = new_id is None
        outcome = 'reinserted'
        logger.info(f'[DebridRepair] reinsert_entry {entry_name!r}: reinserted '
                    f'new_id={new_id} already_existed={already_existed}')

        log_repair_activity(
            item_id=db_item.get('id'),
            title=db_item.get('title'),
            media_type=db_item.get('type'),
            season_number=db_item.get('season_number'),
            episode_number=db_item.get('episode_number'),
            broken_nzb_id=f'debrid:{info_hash}',
            broken_nzb_title=entry_name,
            outcome=outcome,
            triggered_by='debrid_repair',
        )
        # Wait for RD to report the torrent as downloaded, THEN trigger cli_mount sync.
        # Critical: if we sync before RD marks it downloaded, the 2-minute cli_mount
        # refresh cycle will see the entry missing from RD's downloaded list and DELETE
        # the entry from cli_mount storage — losing all renamed filenames permanently.
        import threading as _t
        _new_id = new_id  # capture for closure
        def _wait_then_sync():
            if not _backend_enabled() or not info_hash:
                return
            try:
                rd_id = _new_id
                # If already_existed, find the current RD torrent ID by hash
                if rd_id is None:
                    try:
                        torrents = provider.list_active_torrents() or []
                        for t in torrents:
                            t_hash = (t.get('hash') or '').lower()
                            if t_hash == info_hash.lower():
                                rd_id = t.get('id')
                                break
                    except Exception as _le:
                        logger.debug(f'[DebridRepair] Could not find RD torrent ID for {info_hash}: {_le}')

                # Poll RD until torrent is downloaded (max 3 minutes)
                if rd_id:
                    for poll in range(18):  # 18 × 10s = 3 minutes
                        time.sleep(10)
                        try:
                            info = provider.get_torrent_info(rd_id)
                            status = (info or {}).get('status', '')
                            logger.debug(f'[DebridRepair] RD status poll {poll+1} for {rd_id}: {status}')
                            if status == 'downloaded':
                                logger.info(f'[DebridRepair] RD torrent {rd_id} is downloaded, triggering cli_mount sync')
                                break
                            elif status in ('error', 'magnet_error', 'dead'):
                                logger.warning(f'[DebridRepair] RD torrent {rd_id} failed with status {status!r}')
                                return
                        except Exception as _pe:
                            logger.debug(f'[DebridRepair] RD poll {poll+1} error: {_pe}')
                    else:
                        logger.warning(f'[DebridRepair] RD torrent {rd_id} not downloaded after 3 min polling, syncing anyway')
                else:
                    # No RD ID — wait 15s as best-effort fallback
                    time.sleep(15)

                # Trigger cli_mount sync using the NEW RD torrent ID so it fetches
                # fresh placement data instead of using the stale old placement ID.
                try:
                    _sync_status = _client().sync_torrent(info_hash, rd_id=rd_id or '')
                    if _sync_status == 200:
                        logger.info(f'[DebridRepair] cli_mount sync succeeded for {info_hash} (rdId={rd_id})')
                    else:
                        logger.warning(f'[DebridRepair] cli_mount sync returned HTTP {_sync_status} for {info_hash}')
                except Exception as _se:
                    logger.debug(f'[DebridRepair] cli_mount sync error (non-critical): {_se}')
                # Re-probe health so cli_mount re-validates the file link immediately
                # (health cache has next_check_due_at next week — recheck forces it now)
                try:
                    _rr_status = _client().recheck_entry_health(entry_name, timeout=30)
                    logger.info(f'[DebridRepair] Recheck triggered for {entry_name!r}: HTTP {_rr_status}')
                except Exception as _re:
                    logger.debug(f'[DebridRepair] Recheck error (non-critical): {_re}')
                # Trigger Plex scan so Plex picks up the re-inserted file
                try:
                    from utilities.settings import get_setting as _gs
                    is_episode = _entry_is_episode(entry_name)
                    subfolder = 'shows' if is_episode else 'movies'
                    mount = _gs('Usenet Provider', 'mount_path', '/debrid').rstrip('/')
                    folder_path = f'{mount}/{subfolder}/{entry_name}'
                    section_type = 'show' if is_episode else 'movie'
                    from utilities.plex_functions import scan_and_empty_plex_trash
                    result = scan_and_empty_plex_trash(
                        paths=[folder_path],
                        section_type=section_type,
                        empty_trash=False,
                    )
                    logger.info(f'[DebridRepair] Plex scan triggered for {entry_name!r}: {result}')
                except Exception as _pe:
                    logger.debug(f'[DebridRepair] Plex scan error (non-critical): {_pe}')
            except Exception as _e:
                logger.warning(f'[DebridRepair] _wait_then_sync error for {info_hash}: {_e}')
        _t.Thread(target=_wait_then_sync, daemon=True, name=f'sync-{info_hash[:8]}').start()
        msg = 'Already on RD, sync triggered' if already_existed else f'Re-inserted (new_id={new_id})'
        return {'outcome': outcome, 'success': True, 'message': msg}
    except Exception as e:
        logger.error(f'[DebridRepair] re-add error for {entry_name!r}: {e}')
        return {'outcome': 'error', 'message': str(e)}


# ---------------------------------------------------------------------------
# Pack-aware targeting
#
# cli_mount health reports one torrent entry for a whole season/series pack,
# with broken_files naming the files that actually failed. Matching the torrent
# name returns every episode. Acting on db_items[0] and deleting the torrent
# resets the wrong episode and breaks every sibling symlink.
# ---------------------------------------------------------------------------

_LIVE_STATES = ('Collected', 'Checking', 'Upgrading', 'Adding')
_EP_RE = re.compile(r'[Ss](\d{1,2})[Ee](\d{1,3})')


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _episode_from_text(text):
    if not text:
        return None
    match = _EP_RE.search(str(text))
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _magnet_allows(magnet, info_hash) -> bool:
    """True when this row can still belong to info_hash.

    An empty magnet is not evidence against the row. A magnet that names a
    different hash means the episode was already collected from somewhere else.
    """
    if not info_hash:
        return True
    magnet = (magnet or '').strip()
    if not magnet:
        return True
    return info_hash.lower() in magnet.lower()


def select_broken_db_items(db_items, broken_files, info_hash='', fetch_by_id=None, entry_name=''):
    """Narrow a torrent's DB rows to the files cli_mount flagged.

    Returns (items, status) where status is 'ok', 'partial', or 'unresolved'.
    'unresolved' means several rows matched the torrent and the broken file
    could not be identified — callers must not guess and must not delete it.
    'partial' means some flagged files matched and some did not; repair the
    matches, but keep the torrent.
    With entry_name, rows whose path is the broken file in that folder on the mount
    match whatever hash they were filled by.
    """
    db_items = [i for i in (db_items or []) if isinstance(i, dict)]
    broken_files = [b for b in (broken_files or []) if isinstance(b, dict)]
    by_id = {}
    for item in db_items:
        item_id = _as_int(item.get('id'))
        if item_id is not None:
            by_id[item_id] = item

    if not broken_files:
        if len(db_items) <= 1:
            return db_items, 'ok'
        return [], 'unresolved'

    targets = []
    seen = set()
    missed = False

    def _add(item):
        item_id = _as_int(item.get('id'))
        key = item_id if item_id is not None else id(item)
        if key in seen:
            return
        seen.add(key)
        targets.append(item)

    for broken in broken_files:
        item = None
        cli_id = _as_int(broken.get('cli_debrid_id'))
        if cli_id is not None:
            item = by_id.get(cli_id)
            if item is None and fetch_by_id:
                fetched = fetch_by_id(cli_id)
                if isinstance(fetched, dict):
                    item = fetched
            if item is not None and not _magnet_allows(item.get('filled_by_magnet'), info_hash):
                item = None
        if item is None:
            file_name = broken.get('file_name') or broken.get('filename') or broken.get('name') or ''
            on_path = [r for r in db_items if file_name and entry_name
                       and plays_from_folder(r, entry_name, file_name)]
            if on_path:
                for row in on_path:
                    _add(row)
                continue
            episode_key = _episode_from_text(file_name)
            matches = []
            if episode_key:
                matches = [
                    row for row in db_items
                    if _as_int(row.get('season_number')) == episode_key[0]
                    and _as_int(row.get('episode_number')) == episode_key[1]
                    and _magnet_allows(row.get('filled_by_magnet'), info_hash)
                ]
            if len(matches) == 1:
                item = matches[0]
            elif len(matches) > 1:
                missed = True
            else:
                base = str(file_name).replace('\\', '/').rsplit('/', 1)[-1].lower()
                file_matches = []
                if base:
                    for row in db_items:
                        if not _magnet_allows(row.get('filled_by_magnet'), info_hash):
                            continue
                        blob = ' '.join(filter(None, [
                            row.get('filled_by_file'),
                            row.get('location_on_disk'),
                            row.get('original_path_for_symlink'),
                        ])).lower()
                        if base in blob:
                            file_matches.append(row)
                if len(file_matches) == 1:
                    item = file_matches[0]
                elif len(file_matches) > 1:
                    missed = True
        if item is None:
            missed = True
            continue
        _add(item)

    if not targets:
        return [], 'unresolved'
    if missed:
        return targets, 'partial'
    return targets, 'ok'


def count_torrent_siblings(conn, info_hash: str, entry_name: str, exclude_ids) -> int:
    """Live items, other than exclude_ids, that still need this torrent."""
    info_hash = (info_hash or '').strip()
    entry_name = entry_name or ''
    exclude = []
    for item_id in exclude_ids or []:
        parsed = _as_int(item_id)
        if parsed is not None:
            exclude.append(parsed)
    if not info_hash and not entry_name:
        return 0
    params = list(exclude)
    excl_sql = ''
    if exclude:
        excl_sql = f"AND id NOT IN ({','.join('?' * len(exclude))})"
    params.extend([info_hash, info_hash, entry_name, entry_name])
    row = conn.execute(
        f"""
        SELECT COUNT(*) FROM media_items
        WHERE state IN ('Collected','Checking','Upgrading','Adding')
        {excl_sql}
        AND COALESCE(filled_by_torrent_id, '') NOT LIKE 'nzb:%'
        AND (
            (? != '' AND INSTR(LOWER(COALESCE(filled_by_magnet, '')), LOWER(?)) > 0)
            OR (
                ? != '' AND debrid_folder_name = ?
                AND TRIM(COALESCE(filled_by_magnet, '')) = ''
            )
        )
        """,
        params,
    ).fetchone()
    return row[0] if row else 0


def _torrent_sibling_count(info_hash: str, entry_name: str, exclude_ids) -> int:
    try:
        from database.core import get_db_connection
        conn = get_db_connection()
        try:
            live = count_torrent_siblings(conn, info_hash, entry_name, exclude_ids)
            if not live:
                # Rows filled by another torrent of the same name play from this folder too.
                excluded = {_as_int(i) for i in exclude_ids or []}
                live = len([r for r in _rows_in_folder(conn, entry_name) if r.get('id') not in excluded])
        finally:
            conn.close()
        # Items already sent back to Wanted off this torrent still play their old
        # file from it until their replacement is collected.
        exclude = {_as_int(i) for i in exclude_ids or []}
        waiting = [i for i in rows_waiting_on(info_hash, folder=entry_name) if i not in exclude]
        return live + len(waiting)
    except Exception as e:
        # Fail closed. A lookup error must not be treated as "no siblings".
        logger.warning(
            f'[DebridRepair] sibling lookup failed for {info_hash!r}: {e} — keeping torrent'
        )
        return 1


def _fetch_media_item(item_id):
    try:
        from database.core import get_db_connection
        conn = get_db_connection()
        try:
            row = conn.execute(
                'SELECT * FROM media_items WHERE id = ?', (int(item_id),)
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()
    except Exception as e:
        logger.debug(f'[DebridRepair] media item lookup failed for {item_id}: {e}')
        return None

def _delete_torrent_if_unshared(info_hash: str, entry_name: str, exclude_ids, force_keep: bool = False) -> bool:
    """Delete the cli_mount torrent only when no other live item still uses it."""
    if force_keep:
        logger.info(
            f'[DebridRepair] Keeping torrent {info_hash!r} ({entry_name!r}) — '
            f'not every broken file was identified'
        )
        return False
    siblings = _torrent_sibling_count(info_hash, entry_name, exclude_ids)
    if siblings:
        logger.info(
            f'[DebridRepair] Keeping torrent {info_hash!r} ({entry_name!r}) — '
            f'{siblings} sibling(s) still rely on it'
        )
        return False
    return _delete_from_climount(info_hash, entry_name)

# ---------------------------------------------------------------------------
# Broken files no live item plays (e.g. a debrid takedown inside a big pack)
# ---------------------------------------------------------------------------

# (job, file) pairs already logged as unused this run of the app, so a mount
# that won't clear the record doesn't log the same files every cycle.
_unused_reported = set()


# (row id, file) -> when it was last read and played, so a record the mount keeps
# reporting doesn't get the same file read again every few minutes.
_played_at = {}
_PLAYED_TTL = 6 * 3600


def _source_path(row: dict) -> str:
    """The row's file: where its library symlink points, else its recorded path. A
    library symlink that is gone (or on a disk that is offline) says nothing about the file."""
    location = row.get('location_on_disk') or ''
    try:
        if os.path.islink(location):
            return os.path.join(os.path.dirname(location), os.readlink(location))
    except OSError:
        pass
    if location and os.path.exists(location):
        return location
    return row.get('original_path_for_symlink') or location


def _still_plays(row: dict, fresh: bool = False) -> bool:
    """Read the row's file. Anything but a clear failure counts as playing, and so
    does a missing file while the mount itself isn't there. fresh: read it even when
    it played a short while ago."""
    path = _source_path(row)
    if not path:
        return True
    key = (row.get('id'), path)
    if not fresh and key in _played_at and time.monotonic() - _played_at[key] < _PLAYED_TTL:
        return True
    _played_at.pop(key, None)
    if not os.path.exists(path):
        try:
            return not os.listdir(os.path.dirname(os.path.dirname(path)))
        except OSError:
            return True
    from usenet.repair_engine import probe_file_playable
    plays = probe_file_playable(path)
    if plays:
        _played_at[key] = time.monotonic()
    return plays is not False


def _playing_another_torrent(rows, info_hash: str, fresh: bool = False) -> set:
    """Ids of the rows filled by another torrent of the same name whose file still
    plays. The mount keeps one folder and one broken record per name, so the record
    may be from before that torrent took the folder over."""
    return {r.get('id') for r in rows
            if not _magnet_allows(r.get('filled_by_magnet'), info_hash) and _still_plays(r, fresh)}


_STILL_PLAYS = {'outcome': 'still_plays', 'torrent_deleted': False,
                'message': 'Another torrent of the same name is used here and its file still plays; left alone'}


def _left_playing(entry_name: str, info_hash: str, rows) -> dict:
    """Leave a broken record alone whose file plays. Once a day it is logged and the
    mount is asked to check the release again, which clears a record that is out of date."""
    if not any((r.get('id'), _source_path(r)) in _played_at for r in rows):
        return {**_STILL_PLAYS, 'message': 'Its file could not be checked right now (mount busy or missing); left alone'}
    logger.info(f'[DebridRepair] {entry_name!r}: {_STILL_PLAYS["message"]}')
    if log_once(broken_id=f'debrid:{info_hash}', outcome='still_plays',
                broken_nzb_title=entry_name, triggered_by='debrid_repair'):
        try:
            _client().recheck_entry_health(entry_name)
        except Exception as e:
            logger.debug(f'[DebridRepair] recheck of {entry_name!r} failed: {e}')
    return dict(_STILL_PLAYS)


def _basename(path) -> str:
    return str(path or '').replace('\\', '/').rsplit('/', 1)[-1].strip().lower()


def _file_played_anywhere(conn, base: str, info_hash: str) -> bool:
    """A live row that may sit on this torrent (no magnet recorded, or one
    naming this hash) plays a file with this name (recorded file, real symlink
    source or original name). Rows whose magnet names another torrent or an
    NZB (by magnet or by job id) play their own copy, even under the same file name."""
    esc = base.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    return conn.execute(
        f"SELECT 1 FROM media_items WHERE state IN {_LIVE_STATES!r} AND ("
        "lower(filled_by_file) = ? OR lower(original_filename) = ? "
        "OR lower(original_path_for_symlink) LIKE ? ESCAPE '\\') "
        "AND (filled_by_magnet IS NULL OR filled_by_magnet = '' OR lower(filled_by_magnet) LIKE ?) "
        # An NZB row has no magnet but plays its own copy (it may still carry the pack
        # file's name from before it was replaced).
        "AND COALESCE(filled_by_torrent_id, '') NOT LIKE 'nzb:%' LIMIT 1",
        (base, base, f'%/{esc}', f'%{info_hash.lower()}%'),
    ).fetchone() is not None


def split_unused_broken_files(conn, info_hash: str, broken_files, entry_name: str = ''):
    """Split a torrent's flagged files into (unused, rest).

    unused: no live row of this torrent plays the file, and no live row
    anywhere plays a file of that name. Such a file can't be repaired onto an
    item (the episode matcher would otherwise blame whichever row carries the
    same SxxEyy number, which differs under a chosen episode order). Only
    decided when the torrent still has live rows that all have a recorded
    file; otherwise everything is returned as rest (old behaviour).
    """
    broken_files = [b for b in (broken_files or []) if isinstance(b, dict)]
    if not info_hash or not broken_files:
        return [], broken_files
    rows = [dict(r) for r in conn.execute(
        f"SELECT * FROM media_items "
        f"WHERE state IN {_LIVE_STATES!r} AND lower(filled_by_magnet) LIKE ?",
        (f'%{info_hash.lower()}%',),
    ).fetchall()]
    in_folder = _rows_in_folder(conn, entry_name) if entry_name else []
    # A pack used only by items filled by another torrent of the same name.
    rows = rows or in_folder
    if not rows or not all(r.get('filled_by_file') or r.get('original_path_for_symlink') for r in rows):
        return [], broken_files
    row_ids = {_as_int(r.get('id')) for r in rows}
    played = set()
    for r in rows:
        names = [r.get('filled_by_file'), r.get('original_filename'), r.get('original_path_for_symlink'),
                 r.get('location_on_disk')]
        loc = r.get('location_on_disk')
        if loc:
            try:  # where the symlink really points, in case the recorded names drifted
                if os.path.islink(loc):
                    names.append(os.readlink(loc))
            except OSError:
                pass
        for v in names:
            if v:
                played.add(_basename(v))
    # Rows filled by another torrent of the same name play from this folder too.
    for r in in_folder:
        played.update(_basename(r.get(k)) for k in ('filled_by_file', 'original_path_for_symlink') if r.get(k))
    unused, rest = [], []
    for b in broken_files:
        base = _basename(b.get('file_name') or b.get('filename') or b.get('name'))
        cli_id = _as_int(b.get('cli_debrid_id'))
        if (not base or base in played or (cli_id is not None and cli_id in row_ids)
                or _file_played_anywhere(conn, base, info_hash)):
            rest.append(b)
        else:
            unused.append(b)
    return unused, rest


def _clear_unused_files(entry_name: str, info_hash: str, job_id: str, unused, live_id) -> int:
    """Hide each unused file on the mount (the torrent and its other files
    stay). The built-in engine keys jobs by job id, not torrent hash: an
    unknown id answers 'already_removed' without doing anything, so the job
    id must be sent when there is one. Returns how many were cleared."""
    from usenet.repair_engine import acknowledge_stale_target
    cleared = 0
    for b in unused:
        target = {
            'entry_name': entry_name,
            'file_name': b.get('file_name') or b.get('filename') or b.get('name') or '',
            'info_hash': job_id or info_hash,
            'cli_debrid_id': _as_int(b.get('cli_debrid_id')) or live_id,
            'reason': b.get('reason') or b.get('failure_reason') or '',
        }
        try:
            if acknowledge_stale_target(target):
                cleared += 1
        except Exception as e:
            logger.debug(f'[DebridRepair] unused-file ack error for {target["file_name"]!r}: {e}')
    return cleared


def _handle_unused_files(entry_name: str, info_hash: str, job_id: str, broken_files):
    """Clear flagged files nobody plays. Returns (rest, result): result is the
    finished outcome when every flagged file was unused, else None and rest
    goes on to the normal replace path."""
    try:
        from database.core import get_db_connection
        conn = get_db_connection()
        try:
            unused, rest = split_unused_broken_files(conn, info_hash, broken_files, entry_name)
            live_id = None
            if unused:
                row = conn.execute(
                    f"SELECT id FROM media_items WHERE state IN {_LIVE_STATES!r} "
                    "AND lower(filled_by_magnet) LIKE ? ORDER BY id LIMIT 1",
                    (f'%{info_hash.lower()}%',),
                ).fetchone()
                in_folder = [] if row else _rows_in_folder(conn, entry_name)
                live_id = row[0] if row else (in_folder[0]['id'] if in_folder else None)
        finally:
            conn.close()
    except Exception as e:  # never let this check break a repair: old path
        logger.debug(f'[DebridRepair] unused-file check skipped for {entry_name!r}: {e}')
        return broken_files, None
    if not unused or live_id is None:
        return broken_files, None
    cleared = _clear_unused_files(entry_name, info_hash, job_id, unused, live_id)
    logger.info(
        f'[DebridRepair] {entry_name!r}: {len(unused)} flagged file(s) are not played by any live item; '
        f'hid {cleared} on the mount' + (f', {len(rest)} left for repair' if rest else '')
    )
    key = job_id or info_hash
    new = [b for b in unused if (key, b.get('file_name')) not in _unused_reported]
    if new:
        from database.nzb_repair_activity import log_repair_activity
        _unused_reported.update((key, b.get('file_name')) for b in new)
        log_repair_activity(
            broken_nzb_id=f'debrid:{info_hash}',
            broken_nzb_title=f'{entry_name} — {len(new)} unused file(s)',
            outcome='unused_file',
            triggered_by='debrid_repair',
        )
    if rest:
        return rest, None
    return [], {'outcome': 'unused_file', 'unused': len(unused), 'cleared': cleared,
                'message': f'{len(unused)} flagged file(s) not played by any item; hid {cleared}'}


# ---------------------------------------------------------------------------
# Replace entry (reset the broken file only; keep a shared torrent)
# ---------------------------------------------------------------------------

def replace_entry(entry_name: str, info_hash: str, broken_files=None, job_id: str = '',
                  whole_torrent: bool = False, readd_first: bool = False, fresh: bool = False) -> dict:
    """
    Send the item(s) that play the broken file(s) of a torrent back to Wanted.

    Only the flagged files' items move; a pack's other episodes keep playing.
    The torrent, symlink and media-server entry stay until a replacement is
    collected. A torrent no live item plays is removed when nothing else uses it.
    whole_torrent: the torrent itself is gone from the debrid (its link went
    missing again after a re-add), so every item on it goes back.
    readd_first: before sending anything back, add the same torrent to the debrid
    again, once per REINSERT_ONCE_DAYS (a hoster_unavailable file often returns).
    Only when a library item plays a broken file; the rest of the pack is untouched.
    fresh (a manual click): read files again that played a short while ago.
    """
    try:
        from database.nzb_repair_activity import log_repair_activity

        # Files whose items were already sent back wait for their replacement; its
        # cleanup removes them. Touching the torrent now would delete what still
        # plays until then.
        def _waiting(name=''):
            if not rows_waiting_on(info_hash, name, entry_name):
                return False
            note_waiting_given_up(info_hash, name, broken_id=f'debrid:{info_hash}', broken_title=entry_name,
                                  triggered_by='debrid_repair', folder=entry_name)
            return True

        if broken_files:
            broken_files = [b for b in broken_files
                            if not _waiting(b.get('file_name') or b.get('name') or '')]
            if not broken_files:
                return {'outcome': 'waiting', 'message': 'Already sent back to Wanted; waiting for a replacement'}
        elif _waiting():
            return {'outcome': 'waiting', 'message': 'Already sent back to Wanted; waiting for a replacement'}

        if broken_files:
            # Files no live item plays can't be repaired onto anyone: hide them
            # and repair only the rest (or stop here when nothing is left).
            broken_files, done = _handle_unused_files(entry_name, info_hash, job_id, broken_files)
            if done:
                return done

        db_items = library_rows(entry_name, info_hash)
        def _registered_rows_play_this():
            # The mount still links a copy (e.g. "Name (2)") to items that have
            # since been collected from another torrent: that copy is a leftover.
            for b in broken_files or []:
                cli_id = _as_int(b.get('cli_debrid_id')) if isinstance(b, dict) else None
                row = _fetch_media_item(cli_id) if cli_id is not None else None
                if row and _magnet_allows(row.get('filled_by_magnet'), info_hash):
                    return True
            return False

        if not db_items and not _registered_rows_play_this():
            # No library item, live or not, matches (and the mount names none): another
            # app's torrent, or one of Clyde's whose items all moved on. Only listed here.
            other = _not_clydes(entry_name, info_hash, broken_files)
            if other:
                return other
            log_once(broken_id=f'debrid:{info_hash}', outcome='not_found',
                     broken_nzb_title=entry_name, triggered_by='debrid_repair')
            return {'outcome': 'not_found', 'message': f'No library item uses {entry_name!r}; left on the mount'}
        if db_items is AMBIGUOUS:
            logger.warning(f'[DebridRepair] replace_entry {entry_name!r}: ambiguous multi-version match, skipping without deleting')
            log_once(
                broken_id=f'debrid:{info_hash}', outcome='ambiguous',
                broken_nzb_title=entry_name, triggered_by='debrid_repair',
            )
            return {'outcome': 'ambiguous', 'message': 'Multiple versions ambiguously match — refusing to guess which to repair'}
        if not isinstance(db_items, list):
            db_items = []

        if whole_torrent:
            targets = [r for r in db_items if _magnet_allows(r.get('filled_by_magnet'), info_hash)
                       or plays_from_folder(r, entry_name)]
            status = 'ok' if targets else 'unresolved'
        else:
            targets, status = select_broken_db_items(
                db_items, broken_files or [], info_hash, fetch_by_id=_fetch_media_item, entry_name=entry_name,
            )
        if status == 'unresolved':
            logger.warning(
                f'[DebridRepair] replace_entry {entry_name!r}: {len(db_items)} DB row(s) share this torrent '
                f'and the broken file was not identified — refusing to guess or delete the torrent'
            )
            log_once(
                broken_id=f'debrid:{info_hash}', outcome='ambiguous',
                broken_nzb_title=entry_name, triggered_by='debrid_repair',
            )
            return {
                'outcome': 'ambiguous',
                'message': 'Pack has multiple episodes and the broken file was not identified — torrent left in place',
            }

        # A double episode (S01E01E02) or a file two versions share breaks for every
        # row that plays it: send them back together.
        picked = {_basename(t.get('filled_by_file')) for t in targets if t.get('filled_by_file')}
        have = {t.get('id') for t in targets}
        targets = targets + [
            r for r in db_items
            if r.get('id') not in have and r.get('filled_by_file')
            and _basename(r.get('filled_by_file')) in picked
            and _magnet_allows(r.get('filled_by_magnet'), info_hash)
        ]
        playing = _playing_another_torrent(targets, info_hash, fresh=fresh)
        if playing:
            dead = [t for t in targets if t.get('id') not in playing]
            if not dead:
                return _left_playing(entry_name, info_hash, targets)
            targets = dead
        live = [i for i in targets if i.get('state') in _LIVE_STATES]
        keep_torrent = status == 'partial'

        if not live:
            deleted = _delete_torrent_if_unshared(info_hash, entry_name, set(), force_keep=keep_torrent)
            log_once(broken_id=f'debrid:{info_hash}', outcome='not_found',
                     broken_nzb_title=entry_name, triggered_by='debrid_repair')
            message = f'No DB item found for {entry_name!r}'
            if not deleted:
                message += ' — torrent kept because other items still use it'
            return {'outcome': 'not_found', 'message': message, 'torrent_deleted': deleted}

        from usenet.repair_engine import _junk_nzb_source_reason

        repairable = []
        junk_reason = None
        for item in live:
            reason = _junk_nzb_source_reason(item, item.get('location_on_disk', '') or '')
            if reason:
                junk_reason = reason
                logger.info(
                    f'[DebridRepair] replace_entry {entry_name!r}: junk source ({reason}); '
                    f'skipping item {item.get("id")}'
                )
                continue
            if _is_orphan_entry(item, info_hash):
                logger.info(
                    f'[DebridRepair] replace_entry {entry_name!r}: item {item.get("id")} '
                    f'already collected via {item.get("filled_by_torrent_id")!r}; leaving it'
                )
                continue
            repairable.append(item)

        if not repairable:
            # Only items already playing a different source stop counting: a junk
            # file is left alone, and so is the torrent it still plays from.
            deleted = _delete_torrent_if_unshared(
                info_hash, entry_name, {i.get('id') for i in live if _is_orphan_entry(i, info_hash)},
                force_keep=keep_torrent,
            )
            if junk_reason and not any(_is_orphan_entry(i, info_hash) for i in live):
                sample = live[0]
                log_repair_activity(
                    item_id=sample.get('id'),
                    title=sample.get('title'),
                    media_type=sample.get('type'),
                    season_number=sample.get('season_number'),
                    episode_number=sample.get('episode_number'),
                    broken_nzb_id=f'debrid:{info_hash}',
                    broken_nzb_title=entry_name,
                    replacement_title=junk_reason,
                    outcome='skipped_junk_source',
                    triggered_by='debrid_repair',
                )
                return {'outcome': 'skipped_junk_source', 'message': junk_reason, 'torrent_deleted': False}
            if deleted:
                sample = live[0]
                log_repair_activity(
                    item_id=sample.get('id'),
                    title=sample.get('title'),
                    media_type=sample.get('type'),
                    season_number=sample.get('season_number'),
                    episode_number=sample.get('episode_number'),
                    broken_nzb_id=f'debrid:{info_hash}',
                    broken_nzb_title=entry_name,
                    outcome='orphan_removed',
                    triggered_by='debrid_repair',
                )
                return {'outcome': 'orphan_removed', 'message': 'Orphan entry removed from cli_mount', 'torrent_deleted': True}
            logger.info(
                f'[DebridRepair] replace_entry {entry_name!r}: broken item already replaced; '
                f'torrent kept for siblings'
            )
            return {
                'outcome': 'kept_shared',
                'message': 'Broken item already replaced; torrent kept because other episodes still use it',
                'torrent_deleted': False,
            }

        if readd_first and info_hash:
            readd_id = f'debrid:{info_hash}'
            if logged_recently(readd_id, 'reinserted', hours=1):
                # The mount rechecks a re-added torrent within minutes; until then its
                # old broken record is still listed.
                return {'outcome': 'waiting', 'message': 'Re-added within the hour; waiting for the mount to recheck it'}
            if not logged_recently(readd_id, 'reinserted', hours=REINSERT_ONCE_DAYS * 24):
                logger.info(f'[DebridRepair] {entry_name!r}: re-adding the torrent before sending '
                            f'{len(repairable)} item(s) back to Wanted')
                return _readd_torrent(entry_name, info_hash, repairable[0])
            logger.info(f'[DebridRepair] {entry_name!r} was re-added already and broke again — '
                        f'sending only its broken item(s) back to Wanted')

        reason = (broken_files[0].get('reason') or broken_files[0].get('failure_reason')
                  if broken_files else '') or 'reported broken'
        # The torrent, symlink and media-server entry stay until a replacement is
        # collected; its cleanup removes them (and keeps a torrent siblings use).
        moved = send_broken_to_wanted(
            repairable,
            broken_id=f'debrid:{info_hash}',
            broken_title=entry_name,
            reason=reason.replace('_', ' '),
            triggered_by='debrid_repair',
        )
        outcome = 'sent_to_wanted' if moved else 'no_replacement'
        return {
            'outcome': outcome,
            'success': bool(moved),
            'item_ids': moved,
            'torrent_deleted': False,
        }
    except Exception as e:
        logger.error(f'[DebridRepair] replace_entry error for {entry_name!r}: {e}', exc_info=True)
        return {'outcome': 'error', 'message': str(e)}


# ---------------------------------------------------------------------------
# Full repair cycle
# ---------------------------------------------------------------------------

def run_repair(triggered_by: str = 'scheduled') -> dict:
    """
    Full repair cycle for broken torrent entries.
    - missing_provider_link → reinsert_entry (re-add the same torrent, once)
    - hoster_unavailable → one re-add of the same torrent first, then the broken
      file's item back to Wanted if it breaks again within REINSERT_ONCE_DAYS
    - Other reasons → replace_entry (send the broken file's item back to Wanted)
    """
    if not _repair_lock.acquire(blocking=False):
        logger.info('[DebridRepair] Repair already in progress — skipping')
        return {'skipped': 'already_running'}

    try:
        summary = {
            'broken_found': 0,
            'reinserted': 0,
            'sent_to_wanted': 0,
            'waiting': 0,
            'unused_files': 0,
            'not_found': 0,
            'not_clyde': 0,
            'still_plays': 0,
            'orphan_removed': 0,
            'skipped_junk_source': 0,
            'ambiguous': 0,
            'errors': 0,
        }

        broken = fetch_broken_items()
        summary['broken_found'] = len(broken)

        if not broken:
            logger.info('[DebridRepair] No broken torrent items found — nothing to do')
            return summary

        logger.info(f'[DebridRepair] Processing {len(broken)} broken torrent entries')

        for entry in broken:
            entry_name = entry.get('entry_name') or entry.get('name') or entry.get('title') or ''
            broken_files = entry.get('broken_files') or []
            info_hash = (entry.get('info_hash') or entry.get('hash') or
                         (broken_files[0].get('info_hash') if broken_files else '') or '')
            failure_reason = (entry.get('failure_reason')
                              or (broken_files[0].get('reason') or broken_files[0].get('failure_reason') if broken_files else '')
                              or '')

            if not entry_name:
                logger.debug('[DebridRepair] Skipping entry with no name')
                continue

            try:
                if failure_reason == 'missing_provider_link':
                    result = reinsert_entry(entry_name, info_hash, broken_files=broken_files)
                else:
                    # An unavailable hoster file often comes back when the torrent is
                    # added again: try that once before sending the episode back.
                    result = replace_entry(
                        entry_name, info_hash,
                        broken_files=broken_files,
                        job_id=entry.get('job_id') or '',
                        readd_first=failure_reason in READD_FIRST_REASONS,
                    )
                outcome = result.get('outcome', 'error')
                if outcome == 'unused_file':
                    summary['unused_files'] += result.get('unused', 0)
                elif outcome == 'kept_shared':
                    summary['ambiguous'] += 1
                elif outcome in summary:
                    summary[outcome] += len(result.get('item_ids') or []) or 1
                else:
                    summary['errors'] += 1
                if outcome in ('reinserted', 'orphan_removed'):
                    time.sleep(2)  # these called the debrid; avoid its rate limit
            except Exception as e:
                logger.error(f'[DebridRepair] Error processing {entry_name!r}: {e}', exc_info=True)
                summary['errors'] += 1

        logger.info(f'[DebridRepair] Repair cycle complete: {summary}')
        return summary
    finally:
        _repair_lock.release()

