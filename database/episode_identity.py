"""Stable episode identity for library rows.

A library row's season/episode numbers are positions in the show's chosen
order and move when that order changes. episode_tvdb_id / episode_tmdb_id
say which episode the row is, whatever the numbering.

IDs are filled from cli_battery's episodes by position, and only where a row
has none yet: once set, an ID stays with the row when an order change
renumbers it. Battery and library rows share the chosen order, so matching by
position is right at the moment a row is first filled.
"""
import logging
import os
import sqlite3
from typing import Optional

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


def fill_missing_episode_ids(imdb_id: Optional[str] = None, conn=None) -> int:
    """Fill empty episode IDs from cli_battery; returns the number of rows changed.

    `imdb_id` limits it to one show. Never overwrites an ID already set.
    """
    battery_path = _battery_db_path()
    if not os.path.exists(battery_path):
        return 0
    own_conn = conn is None
    if own_conn:
        conn = get_db_connection()
    attached = False
    try:
        conn.execute(f'ATTACH DATABASE ? AS {BATTERY_ALIAS}', (f'file:{battery_path}?mode=ro',))
        attached = True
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
        if attached:
            try:
                conn.execute(f'DETACH DATABASE {BATTERY_ALIAS}')
            except sqlite3.Error as e:
                logging.debug(f"Detaching battery database failed: {e}")
        if own_conn:
            conn.close()
