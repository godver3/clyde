"""Every state change of every media item, kept in the database.

Triggers on media_items write a row to item_state_history when an item is
added, changes state, or is deleted. Being triggers, they catch every write:
update_media_item_state() and the queue moves, but also the bulk actions,
deletions and maintenance tasks that update media_items with their own SQL.

update_media_item_state() adds a reason to its row (who moved the item and,
where the caller says, why). Rows written by other SQL have none.

Rows older than HISTORY_DAYS are dropped at startup, except each existing
item's newest KEEP_PER_ITEM rows: an item that has sat Collected for a year
still shows how it got there. Deleted items' rows age out like any other.
"""
import contextvars
import inspect
import logging
import os
import sqlite3
from contextlib import contextmanager
from typing import Any, Dict, List, Optional

from .core import get_db_connection

HISTORY_DAYS = 90
KEEP_PER_ITEM = 20
_NOW = "strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"
_REASON_MAX = 300

_TABLE = f'''
    CREATE TABLE IF NOT EXISTS item_state_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        item_id INTEGER NOT NULL,
        old_state TEXT,
        new_state TEXT,
        version TEXT,
        reason TEXT,
        changed_at TEXT NOT NULL DEFAULT ({_NOW})
    )'''

_TRIGGERS = {
    'trg_media_items_state_insert': f'''
        CREATE TRIGGER IF NOT EXISTS trg_media_items_state_insert AFTER INSERT ON media_items
        BEGIN
            INSERT INTO item_state_history (item_id, old_state, new_state, version, changed_at)
            VALUES (NEW.id, NULL, NEW.state, NEW.version, {_NOW});
        END''',
    'trg_media_items_state_update': f'''
        CREATE TRIGGER IF NOT EXISTS trg_media_items_state_update AFTER UPDATE OF state ON media_items
        WHEN OLD.state IS NOT NEW.state
        BEGIN
            INSERT INTO item_state_history (item_id, old_state, new_state, version, changed_at)
            VALUES (NEW.id, OLD.state, NEW.state, NEW.version, {_NOW});
        END''',
    'trg_media_items_state_delete': f'''
        CREATE TRIGGER IF NOT EXISTS trg_media_items_state_delete AFTER DELETE ON media_items
        BEGIN
            INSERT INTO item_state_history (item_id, old_state, new_state, version, changed_at)
            VALUES (OLD.id, OLD.state, 'Deleted', OLD.version, {_NOW});
        END''',
}


def ensure_state_history(conn) -> None:
    """Create the history table, its index and the triggers (idempotent)."""
    conn.execute(_TABLE)
    conn.execute('CREATE INDEX IF NOT EXISTS idx_item_state_history_item ON item_state_history(item_id, id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_item_state_history_changed ON item_state_history(changed_at)')
    for sql in _TRIGGERS.values():
        conn.execute(sql)


def prune_state_history(days: int = HISTORY_DAYS, conn=None, keep_per_item: int = KEEP_PER_ITEM) -> int:
    """Drop history rows older than `days`, but never an existing item's newest
    `keep_per_item` rows; returns how many were dropped."""
    own_conn = conn is None
    if own_conn:
        conn = get_db_connection()
    try:
        cursor = conn.execute(
            """DELETE FROM item_state_history
               WHERE changed_at < strftime('%Y-%m-%dT%H:%M:%fZ', 'now', ?)
                 AND (item_id NOT IN (SELECT id FROM media_items)
                      OR id NOT IN (SELECT id FROM (
                             SELECT id, ROW_NUMBER() OVER (PARTITION BY item_id ORDER BY id DESC) AS newest
                             FROM item_state_history)
                         WHERE newest <= ?))""",
            (f'-{int(days)} days', int(keep_per_item)))
        conn.commit()
        removed = cursor.rowcount or 0
        if removed:
            logging.info(f"Pruned {removed} item state history rows older than {days} days")
        return removed
    except Exception as e:
        logging.warning(f"Could not prune item state history: {e}")
        return 0
    finally:
        if own_conn:
            conn.close()


_reason: contextvars.ContextVar = contextvars.ContextVar('state_change_reason', default=None)


@contextmanager
def state_change_reason(reason: str):
    """State changes made inside the block record `reason` ("no results, wake
    limit 3/3 reached"), however deep the move helpers call down."""
    token = _reason.set(reason)
    try:
        yield
    finally:
        _reason.reset(token)


def current_reason() -> Optional[str]:
    return _reason.get()


_SKIP_DIRS = (os.sep + 'database' + os.sep,)
_SKIP_FILES = ('queue_manager.py', 'log_context.py', 'state_history.py', 'contextlib.py', 'functools.py')


def caller_reason() -> Optional[str]:
    """'module.function' of the code that asked for the state change: the
    first frame outside the database package, the queue manager's move
    helpers and decorators."""
    frame = inspect.currentframe()
    try:
        frame = frame.f_back if frame else None
        while frame:
            path = frame.f_code.co_filename
            if not (any(d in path for d in _SKIP_DIRS) or os.path.basename(path) in _SKIP_FILES):
                module = os.path.splitext(os.path.basename(path))[0]
                return f"{module}.{frame.f_code.co_name}"
            frame = frame.f_back
        return None
    finally:
        del frame


def set_reason(conn, item_id, new_state, reason: Optional[str]) -> None:
    """Put `reason` on the item's newest history row for `new_state`, if it
    has none. Call in the transaction that changed the state."""
    if not reason:
        return
    try:
        conn.execute(
            'UPDATE item_state_history SET reason = ? WHERE id = '
            '(SELECT MAX(id) FROM item_state_history WHERE item_id = ?) AND new_state IS ? AND reason IS NULL',
            (str(reason)[:_REASON_MAX], item_id, new_state))
    except sqlite3.Error as e:
        # No history table (not migrated yet): the state change itself must still go through
        logging.debug(f"Could not record the reason for item {item_id} -> {new_state}: {e}")


def set_reasons(conn, item_ids, new_state, reason: Optional[str]) -> None:
    """set_reason() for each of `item_ids`: for SQL that changes many rows' state."""
    for item_id in item_ids or ():
        set_reason(conn, item_id, new_state, reason)


def item_history(item_id, limit: int = 200) -> List[Dict[str, Any]]:
    """The item's state changes, newest first."""
    conn = get_db_connection()
    try:
        rows = conn.execute(
            'SELECT old_state, new_state, version, reason, changed_at FROM item_state_history '
            'WHERE item_id = ? ORDER BY id DESC LIMIT ?', (item_id, int(limit))).fetchall()
        return [dict(zip(('old_state', 'new_state', 'version', 'reason', 'changed_at'), tuple(r))) for r in rows]
    finally:
        conn.close()


def history_started_at() -> Optional[str]:
    """When the oldest history row still kept was written; None if there is none."""
    conn = get_db_connection()
    try:
        row = conn.execute('SELECT MIN(changed_at) FROM item_state_history').fetchone()
        return row[0] if row else None
    except Exception:
        return None
    finally:
        conn.close()
