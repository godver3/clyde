import logging

from database.core import get_db_connection

logger = logging.getLogger(__name__)

_PRUNE_DAYS = 90



def create_nzb_repair_activity_table() -> None:
    conn = get_db_connection()
    try:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS nzb_repair_activity (
                id                   INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id              INTEGER,
                title                TEXT,
                media_type           TEXT,
                season_number        INTEGER,
                episode_number       INTEGER,
                broken_nzb_id        TEXT,
                broken_nzb_title     TEXT,
                replacement_nzb_id   TEXT,
                replacement_title    TEXT,
                outcome              TEXT NOT NULL DEFAULT 'unknown',
                triggered_by         TEXT NOT NULL DEFAULT 'scheduled',
                repair_attempts      INTEGER DEFAULT 0,
                last_repair_at       TIMESTAMP,
                next_repair_at       TIMESTAMP,
                updated_at           TIMESTAMP,
                created_at           TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_nzb_repair_created
                ON nzb_repair_activity (created_at);
            CREATE INDEX IF NOT EXISTS idx_nzb_repair_outcome
                ON nzb_repair_activity (outcome);
            CREATE INDEX IF NOT EXISTS idx_nzb_repair_item
                ON nzb_repair_activity (item_id);
            CREATE INDEX IF NOT EXISTS idx_nzb_repair_broken_id
                ON nzb_repair_activity (broken_nzb_id);
        """)
        # Migrate existing tables that lack the new columns
        try:
            conn.execute("ALTER TABLE nzb_repair_activity ADD COLUMN repair_attempts INTEGER DEFAULT 0")
        except Exception:
            pass
        try:
            conn.execute("ALTER TABLE nzb_repair_activity ADD COLUMN last_repair_at TIMESTAMP")
        except Exception:
            pass
        try:
            conn.execute("ALTER TABLE nzb_repair_activity ADD COLUMN next_repair_at TIMESTAMP")
        except Exception:
            pass
        try:
            conn.execute("ALTER TABLE nzb_repair_activity ADD COLUMN updated_at TIMESTAMP")
        except Exception:
            pass
        try:
            # Set by "Clear log": the row is hidden from the page but still counts
            # for what repair remembers (a torrent re-added this week, an item that
            # already broke on this torrent) until the 90-day prune.
            conn.execute("ALTER TABLE nzb_repair_activity ADD COLUMN cleared_at TIMESTAMP")
        except Exception:
            pass
        conn.commit()
    except Exception as e:
        logger.warning(f"[NZBRepair] Could not create activity table: {e}")
    finally:
        conn.close()


def log_repair_activity(
    *,
    item_id: int = None,
    title: str = None,
    media_type: str = None,
    season_number: int = None,
    episode_number: int = None,
    broken_nzb_id: str = None,
    broken_nzb_title: str = None,
    replacement_nzb_id: str = None,
    replacement_title: str = None,
    outcome: str,
    triggered_by: str = 'scheduled',
    repair_attempts: int = 0,
    next_repair_at=None,
) -> None:
    """outcome: 'sent_to_wanted' | 'reinserted' | 'waiting' | 'not_found' | 'orphan_removed' |
                'ambiguous' | 'unused_file' | 'still_plays' | 'skipped_junk_source' | 'kept_shared' | 'error'.
    Rows written before repairs went through Wanted can also hold 'replaced',
    'no_replacement', 'submission_failed', 'plex_deleted', 'skipped_max_attempts',
    'manual_retry' or 'cancelled'."""
    try:
        from datetime import datetime as _dt
        now = _dt.utcnow().strftime('%Y-%m-%d %H:%M:%S')
        conn = get_db_connection()
        conn.execute(
            """INSERT INTO nzb_repair_activity
               (item_id, title, media_type, season_number, episode_number,
                broken_nzb_id, broken_nzb_title, replacement_nzb_id, replacement_title,
                outcome, triggered_by, repair_attempts, last_repair_at, next_repair_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (item_id, title, media_type, season_number, episode_number,
             broken_nzb_id, broken_nzb_title, replacement_nzb_id, replacement_title,
             outcome, triggered_by, repair_attempts, now, next_repair_at),
        )
        conn.commit()
        conn.execute(
            f"DELETE FROM nzb_repair_activity WHERE created_at < datetime('now', '-{_PRUNE_DAYS} days')"
        )
        conn.commit()
        conn.close()
    except Exception as e:
        logger.debug(f"[NZBRepair] log_repair_activity error: {e}")

def clear_repair_activity(source: str = None) -> int:
    """
    Clear the repair log: hide its entries from the Repairs page and its counts.
    They aren't deleted, because repair reads them to remember what it already
    did (utilities/repair.logged_recently, _sent_back_before): deleting them made
    a cleared log re-add a torrent already re-added this week. The 90-day prune
    deletes them as before.
    source='usenet'  → only NZB entries (broken_nzb_id NOT LIKE 'debrid:%')
    source='debrid'  → only debrid entries (broken_nzb_id LIKE 'debrid:%')
    source=None      → all entries
    Returns the number of rows deleted.
    """
    conn = get_db_connection()
    try:
        if source == 'usenet':
            where = "AND (broken_nzb_id NOT LIKE 'debrid:%' OR broken_nzb_id IS NULL OR broken_nzb_id = '')"
        elif source == 'debrid':
            where = "AND broken_nzb_id LIKE 'debrid:%'"
        else:
            where = ""
        cur = conn.execute(
            f"UPDATE nzb_repair_activity SET cleared_at = CURRENT_TIMESTAMP WHERE cleared_at IS NULL {where}")
        conn.commit()
        return cur.rowcount
    except Exception as e:
        logger.error(f"[NZBRepair] clear_repair_activity error: {e}")
        return 0
    finally:
        conn.close()


def get_repair_activity(limit: int = 100, offset: int = 0, outcome: str = None, source: str = None):
    """
    Get repair activity log entries.
    source='usenet'  → only NZB entries (broken_nzb_id NOT LIKE 'debrid:%')
    source='debrid'  → only debrid entries (broken_nzb_id LIKE 'debrid:%')
    source=None      → all entries
    """
    conn = get_db_connection()
    try:
        # Build WHERE clause
        conditions = ["cleared_at IS NULL"]
        params = []
        if outcome:
            conditions.append("outcome = ?")
            params.append(outcome)
        if source == 'usenet':
            conditions.append("(broken_nzb_id NOT LIKE 'debrid:%' OR broken_nzb_id IS NULL OR broken_nzb_id = '')")
        elif source == 'debrid':
            conditions.append("broken_nzb_id LIKE 'debrid:%'")
        where = f"WHERE {' AND '.join(conditions)}"

        total = conn.execute(
            f"SELECT COUNT(*) FROM nzb_repair_activity {where}", params
        ).fetchone()[0]
        rows = conn.execute(
            f"SELECT * FROM nzb_repair_activity {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
            params + [limit, offset],
        ).fetchall()
        result = [dict(r) for r in rows]

        # A sent_to_wanted row is settled by the normal pipeline, not by repair:
        # read the item's current state so the log can say whether it is still
        # waiting or which release replaced the broken one.
        item_ids = [r['item_id'] for r in result if r.get('outcome') == 'sent_to_wanted' and r.get('item_id')]
        if item_ids:
            placeholders = ','.join('?' * len(item_ids))
            states = {sr[0]: (sr[1], sr[2]) for sr in conn.execute(
                f"SELECT id, state, filled_by_title FROM media_items WHERE id IN ({placeholders})", item_ids
            ).fetchall()}
            for r in result:
                if r.get('outcome') == 'sent_to_wanted' and r.get('item_id') in states:
                    state, filled_by_title = states[r['item_id']]
                    r['current_item_state'] = state
                    if state == 'Collected' and filled_by_title:
                        r['current_replacement_title'] = filled_by_title

        return result, total
    except Exception as e:
        logger.debug(f"[NZBRepair] get_repair_activity error: {e}")
        return [], 0
    finally:
        conn.close()


def get_repair_stats(days: int = 30, source: str = None) -> dict:
    conn = get_db_connection()
    try:
        since = f"datetime('now', '-{days} days')"
        source_filter = ""
        if source == 'usenet':
            source_filter = " AND (broken_nzb_id NOT LIKE 'debrid:%' OR broken_nzb_id IS NULL OR broken_nzb_id = '')"
        elif source == 'debrid':
            source_filter = " AND broken_nzb_id LIKE 'debrid:%'"
        rows = conn.execute(
            f"SELECT outcome, COUNT(*) FROM nzb_repair_activity "
            f"WHERE created_at >= {since} AND cleared_at IS NULL{source_filter} GROUP BY outcome"
        ).fetchall()
        stats = {r[0]: r[1] for r in rows}
        # 'replaced' and 'plex_deleted' are older rows that meant the same thing.
        return {
            'sent_to_wanted': stats.get('sent_to_wanted', 0) + stats.get('replaced', 0) + stats.get('plex_deleted', 0),
            'reinserted': stats.get('reinserted', 0),
            'not_found': stats.get('not_found', 0) + stats.get('orphan_removed', 0),
            'skipped': stats.get('ambiguous', 0) + stats.get('skipped_junk_source', 0),
            'error': stats.get('error', 0),
            'total': sum(stats.values()),
        }
    except Exception as e:
        logger.debug(f"[NZBRepair] get_repair_stats error: {e}")
        return {k: 0 for k in ('sent_to_wanted', 'reinserted', 'not_found', 'skipped', 'error', 'total')}
    finally:
        conn.close()
