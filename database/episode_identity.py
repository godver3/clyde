"""Stable episode identity for library rows.

A library row's season/episode numbers are positions in the show's chosen
order and move when that order changes. episode_tvdb_id / episode_tmdb_id
say which episode the row is, whatever the numbering.

IDs are filled from cli_battery's episodes by position, and only where a row
has none yet: once set, an ID stays with the row when an order change
renumbers it. Battery and library rows share the chosen order, so matching by
position is right at the moment a row is first filled.

A row whose ID battery now has at another position was renumbered by the
metadata source since (renumbered_rows). That is only reported: the Database
page lists it, nothing moves it.
"""
import logging
import os
import sqlite3
from contextlib import contextmanager
from typing import Any, Dict, List, Optional

from .core import get_db_connection

ID_COLUMNS = ('episode_tvdb_id', 'episode_tmdb_id')
BATTERY_ALIAS = 'battery_ids'


def ensure_episode_identity_columns(conn) -> None:
    """Add the ID columns and their index to media_items (idempotent)."""
    columns = {row[1] for row in conn.execute('PRAGMA table_info(media_items)')}
    for column in ID_COLUMNS:
        if column not in columns:
            conn.execute(f'ALTER TABLE media_items ADD COLUMN {column} TEXT')
            logging.info(f"Added {column} column to media_items table.")
    conn.execute('CREATE INDEX IF NOT EXISTS idx_media_items_episode_tvdb_id '
                 'ON media_items(episode_tvdb_id) WHERE episode_tvdb_id IS NOT NULL')


def _battery_db_path() -> str:
    return os.path.join(os.environ.get('USER_DB_CONTENT', '/user/db_content'), 'cli_battery.db')


_BATTERY_EPISODES = f'''
    SELECT i.imdb_id, s.season_number, e.episode_number, e.tvdb_id, e.tmdb_id
    FROM {BATTERY_ALIAS}.episodes e
    JOIN {BATTERY_ALIAS}.seasons s ON s.id = e.season_id
    JOIN {BATTERY_ALIAS}.items i ON i.id = s.item_id'''


@contextmanager
def _battery_attached(conn):
    """`conn` with cli_battery attached read-only as BATTERY_ALIAS; yields False
    (nothing attached) when there is no battery database."""
    battery_path = _battery_db_path()
    if not os.path.exists(battery_path):
        yield False
        return
    conn.execute(f'ATTACH DATABASE ? AS {BATTERY_ALIAS}', (f'file:{battery_path}?mode=ro',))
    try:
        yield True
    finally:
        try:
            conn.execute(f'DETACH DATABASE {BATTERY_ALIAS}')
        except sqlite3.Error as e:
            logging.debug(f"Detaching battery database failed: {e}")


def fill_missing_episode_ids(imdb_id: Optional[str] = None, conn=None) -> int:
    """Fill empty episode IDs from cli_battery; returns the number of rows changed.

    `imdb_id` limits it to one show. Never overwrites an ID already set.
    """
    own_conn = conn is None
    if own_conn:
        conn = get_db_connection()
    try:
        with _battery_attached(conn) as attached:
            if not attached:
                return 0
            show_filter = 'AND media_items.imdb_id = ?' if imdb_id else ''
            battery_filter = 'WHERE i.imdb_id = ?' if imdb_id else ''
            params = [imdb_id, imdb_id] if imdb_id else []
            cursor = conn.execute(f'''
                UPDATE media_items SET
                    episode_tvdb_id = COALESCE(media_items.episode_tvdb_id, b.tvdb_id),
                    episode_tmdb_id = COALESCE(media_items.episode_tmdb_id, b.tmdb_id)
                FROM ({_BATTERY_EPISODES} {battery_filter}) AS b
                WHERE media_items.type = 'episode'
                  AND b.imdb_id = media_items.imdb_id
                  AND b.season_number = media_items.season_number
                  AND b.episode_number = media_items.episode_number
                  AND ((media_items.episode_tvdb_id IS NULL AND b.tvdb_id IS NOT NULL)
                       OR (media_items.episode_tmdb_id IS NULL AND b.tmdb_id IS NOT NULL))
                  {show_filter}
            ''', params)
            changed = cursor.rowcount or 0
            conn.commit()
        if changed:
            logging.info(f"Filled episode IDs on {changed} library rows"
                         + (f" for {imdb_id}" if imdb_id else ""))
        return changed
    except sqlite3.Error as e:
        logging.warning(f"Could not fill episode IDs{f' for {imdb_id}' if imdb_id else ''}: {e}")
        try:
            conn.rollback()
        except sqlite3.Error:
            pass
        return 0
    finally:
        if own_conn:
            conn.close()


def _positions_by_id(kind: str, battery_filter: str) -> str:
    """Battery's position of each episode ID of one kind, per show; IDs on more
    than one position are left out (they can't say where an episode is)."""
    return f'''
        SELECT i.imdb_id AS imdb_id, e.{kind}_id AS episode_id,
               MIN(s.season_number) AS season_number, MIN(e.episode_number) AS episode_number
        FROM {BATTERY_ALIAS}.episodes e
        JOIN {BATTERY_ALIAS}.seasons s ON s.id = e.season_id
        JOIN {BATTERY_ALIAS}.items i ON i.id = s.item_id
        WHERE e.{kind}_id IS NOT NULL {battery_filter}
        GROUP BY i.imdb_id, e.{kind}_id
        HAVING COUNT(*) = 1'''


def renumbered_rows(imdb_id: Optional[str] = None, conn=None) -> List[Dict[str, Any]]:
    """Library episode rows whose episode battery now has at another position.

    Matched by TVDB ID, or by TMDB ID for rows without one. Each entry: id,
    imdb_id, title, version, state, season, episode (the row's), now_season,
    now_episode (battery's), matched_by.
    """
    own_conn = conn is None
    if own_conn:
        conn = get_db_connection()
    try:
        with _battery_attached(conn) as attached:
            if not attached:
                return []
            battery_filter = 'AND i.imdb_id = ?' if imdb_id else ''
            show_filter = 'AND m.imdb_id = ?' if imdb_id else ''
            parts, params = [], []
            for kind, row_filter in (('tvdb', ''), ('tmdb', 'AND m.episode_tvdb_id IS NULL')):
                parts.append(f'''
                    SELECT m.id, m.imdb_id, m.title, m.version, m.state, m.season_number, m.episode_number,
                           b.season_number, b.episode_number, '{kind}'
                    FROM media_items m
                    JOIN ({_positions_by_id(kind, battery_filter)}) b
                      ON b.imdb_id = m.imdb_id AND b.episode_id = m.episode_{kind}_id
                    WHERE m.type = 'episode' {row_filter} {show_filter}
                      AND (b.season_number IS NOT m.season_number OR b.episode_number IS NOT m.episode_number)''')
                params += [imdb_id, imdb_id] if imdb_id else []
            rows = conn.execute(' UNION ALL '.join(parts) + ' ORDER BY 2, 6, 7, 4', params).fetchall()
    except sqlite3.Error as e:
        logging.warning(f"Could not check for renumbered episodes{f' of {imdb_id}' if imdb_id else ''}: {e}")
        return []
    finally:
        if own_conn:
            conn.close()
    keys = ('id', 'imdb_id', 'title', 'version', 'state', 'season', 'episode',
            'now_season', 'now_episode', 'matched_by')
    return [dict(zip(keys, tuple(row))) for row in rows]


LOGGED_PER_CHECK = 20


def log_renumbered(imdb_id: Optional[str] = None) -> int:
    """Log the rows renumbered_rows() finds; returns how many there are."""
    rows = renumbered_rows(imdb_id)
    for row in rows[:LOGGED_PER_CHECK]:
        logging.warning(
            f"[EpisodeIdentity] {row['title']} [{row['version']}] row {row['id']} is S{row['season']}E{row['episode']}, "
            f"but its episode ({row['matched_by'].upper()} ID) is now S{row['now_season']}E{row['now_episode']} "
            f"in the metadata. Not moved; Database page, state 'Renumbered' lists these.")
    if len(rows) > LOGGED_PER_CHECK:
        logging.warning(f"[EpisodeIdentity] ...and {len(rows) - LOGGED_PER_CHECK} more renumbered rows")
    return len(rows)
