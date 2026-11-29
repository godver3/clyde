"""Persist rolling repair scan runs and the last check for each mount entry."""

from contextlib import closing
import json
import os
from pathlib import Path
from threading import RLock
import time as clock
from time import time

from database.core import get_db_connection

REPAIR_SCAN_RUN_LIMIT = 200
repair_scan_control_lock = RLock()


def _control_path():
    return Path(os.environ.get('USER_DB_CONTENT', '/user/db_content')) / 'repair_scan_control.json'


def read_repair_scan_control():
    """The saved pause/skip, or None. A damaged file is ignored (and removed) rather
    than breaking the scan and the history page."""
    try:
        control = json.loads(_control_path().read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        control = None
    if (isinstance(control, dict) and control.get('action') in ('paused', 'skipped')
            and isinstance(control.get('window_start'), (int, float))):
        return control
    try:
        _control_path().unlink(missing_ok=True)
    except OSError:
        pass
    return None


def _write_repair_scan_control(control):
    path = _control_path()
    if control is None:
        path.unlink(missing_ok=True)
    else:
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(control))
        temporary.replace(path)


def repair_scan_blocked(window_start):
    with repair_scan_control_lock:
        control = read_repair_scan_control()
        return control is not None and control['window_start'] == window_start


def expire_repair_scan_control(control, window_start):
    if control is None or control['window_start'] == window_start:
        return control
    if control['action'] == 'paused':
        with closing(get_db_connection()) as conn, conn:
            conn.execute("""
                UPDATE repair_scan_runs
                SET status = 'window_closed', ended_at = ?,
                    message = 'The repair window closed while the scan was paused.'
                WHERE window_start = ? AND status = 'paused'
            """, (clock.time(), control['window_start']))
    _write_repair_scan_control(None)
    return None


def _prune_runs(conn):
    conn.execute("""
        DELETE FROM repair_scan_runs
        WHERE id <= (SELECT id FROM repair_scan_runs ORDER BY id DESC LIMIT 1 OFFSET ?)
    """, (REPAIR_SCAN_RUN_LIMIT,))


def change_repair_scan_control(action, control, bounds, now, window_open):
    """Apply a validated control with the caller holding repair_scan_control_lock."""
    window_start, window_end = bounds
    at = now.timestamp()
    new_control = None
    if action in ('pause', 'skip'):
        new_control = {
            'window_start': window_start,
            'action': 'paused' if action == 'pause' else 'skipped',
            'at': at,
        }

    written = False
    try:
        with closing(get_db_connection()) as conn, conn:
            if action == 'unskip':
                conn.execute("DELETE FROM repair_scan_runs WHERE window_start = ? AND status = 'skipped'",
                             (window_start,))
            elif action == 'resume':
                conn.execute("""
                    UPDATE repair_scan_runs SET status = 'running', message = ''
                    WHERE window_start = ? AND status = 'paused'
                """, (window_start,))
            else:
                status = new_control['action']
                message = f"Paused by you at {now:%H:%M}" if action == 'pause' else 'Skipped by you.'
                ended_at = None if action == 'pause' else (at if window_open else window_end)
                row = conn.execute("""
                    SELECT id, status FROM repair_scan_runs WHERE window_start = ? ORDER BY id DESC LIMIT 1
                """, (window_start,)).fetchone()
                if row is None or row['status'] not in ('running', 'paused'):
                    # No run yet this window, or it already ended (stopped by a restart,
                    # error): record the pause/skip as its own row so history matches.
                    conn.execute("""
                        INSERT INTO repair_scan_runs
                            (window_start, started_at, ended_at, status, total, remaining, message)
                        VALUES (?, ?, ?, ?, 0, 0, ?)
                    """, (window_start, at if window_open else window_start, ended_at, status, message))
                    _prune_runs(conn)
                elif row['status'] in ('running', 'paused'):
                    conn.execute("""
                        UPDATE repair_scan_runs SET status = ?, ended_at = ?, message = ? WHERE id = ?
                    """, (status, ended_at, message, row['id']))
            _write_repair_scan_control(new_control)
            written = True
    except Exception:
        if written:
            _write_repair_scan_control(control)
        raise

    return new_control


def create_repair_scan_table():
    """Ensure the scan tables exist and reconcile history during startup."""
    with closing(get_db_connection()) as conn, conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS repair_scan_checks (
                entry_name TEXT NOT NULL,
                protocol TEXT NOT NULL,
                last_checked_at REAL NOT NULL,
                PRIMARY KEY (protocol, entry_name)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS repair_scan_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                window_start REAL,
                started_at REAL NOT NULL,
                ended_at REAL,
                status TEXT NOT NULL DEFAULT 'running',
                total INTEGER NOT NULL,
                remaining INTEGER NOT NULL,
                nzb_checked INTEGER NOT NULL DEFAULT 0,
                nzb_broken INTEGER NOT NULL DEFAULT 0,
                torrent_checked INTEGER NOT NULL DEFAULT 0,
                torrent_broken INTEGER NOT NULL DEFAULT 0,
                message TEXT NOT NULL DEFAULT ''
            )
        """)
        columns = {row['name'] for row in conn.execute("PRAGMA table_info(repair_scan_runs)")}
        if 'window_start' not in columns:
            conn.execute("ALTER TABLE repair_scan_runs ADD COLUMN window_start REAL")
        conn.execute("""
            UPDATE repair_scan_runs
            SET status = 'stopped', ended_at = ?, message = 'Interrupted by Clyde restart.'
            WHERE status = 'running'
        """, (clock.time(),))


def get_active_repair_scan_run(window_start):
    with closing(get_db_connection()) as conn:
        row = conn.execute("""
            SELECT id FROM repair_scan_runs WHERE window_start = ? AND status = 'running'
            ORDER BY id DESC LIMIT 1
        """, (window_start,)).fetchone()
        return row['id'] if row else None


def start_repair_scan_run(total, remaining, window_start=None, run_id=None):
    with closing(get_db_connection()) as conn, conn:
        if run_id is not None:
            conn.execute("""
                UPDATE repair_scan_runs SET total = ?, remaining = ?
                WHERE id = ? AND status = 'running' AND total = 0
            """, (total, remaining, run_id))
            return run_id
        cursor = conn.execute("""
            INSERT INTO repair_scan_runs (started_at, total, remaining, window_start)
            VALUES (?, ?, ?, ?)
        """, (clock.time(), total, remaining, window_start))
        _prune_runs(conn)
        return cursor.lastrowid


def record_repair_scan_result(run_id, protocol, broken):
    with closing(get_db_connection()) as conn, conn:
        conn.execute("""
            UPDATE repair_scan_runs
            SET remaining = MAX(0, remaining - 1),
                nzb_checked = nzb_checked + (? = 'nzb'),
                nzb_broken = nzb_broken + (? = 'nzb' AND ?),
                torrent_checked = torrent_checked + (? = 'torrent'),
                torrent_broken = torrent_broken + (? = 'torrent' AND ?)
            WHERE id = ?
        """, (protocol, protocol, broken, protocol, protocol, broken, run_id))


def finish_repair_scan_run(run_id, status, message):
    with repair_scan_control_lock, closing(get_db_connection()) as conn, conn:
        conn.execute("""
            UPDATE repair_scan_runs
            SET status = ?, ended_at = ?,
                message = CASE WHEN status = 'paused' AND ? = 'window_closed'
                    THEN 'The repair window closed while the scan was paused.' ELSE ? END,
                remaining = CASE WHEN ? = 'finished' THEN 0 ELSE remaining END
            WHERE id = ? AND (status = 'running'
                              OR (status = 'paused' AND ? IN ('window_closed', 'finished')))
        """, (status, clock.time(), status, message, status, run_id, status))


def get_repair_scan_history(limit, offset, *, started_before=None):
    with closing(get_db_connection()) as conn, conn:
        conn.execute("BEGIN")
        total, running = conn.execute("""
            SELECT COUNT(*), MAX(status = 'running') FROM repair_scan_runs
            WHERE (? IS NULL OR status != 'skipped' OR started_at <= ?)
        """, (started_before, started_before)).fetchone()
        latest = conn.execute("SELECT total FROM repair_scan_runs WHERE total > 0 ORDER BY id DESC LIMIT 1").fetchone()
        checked_ever, oldest_check_at = conn.execute("""
            SELECT COUNT(*), MIN(last_checked_at) FROM repair_scan_checks
        """).fetchone()
        rows = conn.execute("""
            SELECT id, started_at, ended_at, status, total, remaining, message,
                   nzb_checked, nzb_broken, torrent_checked, torrent_broken
            FROM repair_scan_runs
            WHERE (? IS NULL OR status != 'skipped' OR started_at <= ?)
            ORDER BY id DESC LIMIT ? OFFSET ?
        """, (started_before, started_before, limit, offset)).fetchall()

    runs = []
    for row in map(dict, rows):
        by_protocol = {
            protocol: {metric: row.pop(f'{protocol}_{metric}') for metric in ('checked', 'broken')}
            for protocol in ('nzb', 'torrent')
        }
        row['by_protocol'] = by_protocol
        row['checked'] = sum(counts['checked'] for counts in by_protocol.values())
        row['broken'] = sum(counts['broken'] for counts in by_protocol.values())
        if row['status'] == 'window_closed' and row['remaining']:
            row['message'] += f" {row['remaining']} file(s) couldn't be checked and can be retried next window."
        runs.append(row)

    return runs, total, {
        'running': bool(running),
        'library_total': latest['total'] if latest else 0,
        'checked_ever': checked_ever,
        'oldest_check_at': oldest_check_at,
    }


def load_repair_scan_checks(protocol, listed_names):
    """Return the surviving check times from a successful provider listing."""
    conn = get_db_connection()
    try:
        with conn:
            checks = dict(conn.execute(
                "SELECT entry_name, last_checked_at FROM repair_scan_checks WHERE protocol = ?",
                (protocol,),
            ))
            removed = checks.keys() - listed_names
            if removed:
                conn.executemany(
                    "DELETE FROM repair_scan_checks WHERE protocol = ? AND entry_name = ?",
                    ((protocol, name) for name in removed),
                )
                for name in removed:
                    del checks[name]
            return checks
    finally:
        conn.close()


def record_repair_scan_check(protocol, entry_name, *, checked_at=None):
    if checked_at is None:
        checked_at = time()
    conn = get_db_connection()
    try:
        with conn:
            conn.execute("""
                INSERT INTO repair_scan_checks (protocol, entry_name, last_checked_at)
                VALUES (?, ?, ?)
                ON CONFLICT (protocol, entry_name) DO UPDATE SET
                    last_checked_at = excluded.last_checked_at
            """, (protocol, entry_name, checked_at))
    finally:
        conn.close()
