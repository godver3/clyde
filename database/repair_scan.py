"""Persist Clyde's last completed rolling health check for each mount entry."""

from time import time

from database.core import get_db_connection


def create_repair_scan_table():
    conn = get_db_connection()
    try:
        with conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS repair_scan_checks (
                    entry_name TEXT NOT NULL,
                    protocol TEXT NOT NULL,
                    last_checked_at REAL NOT NULL,
                    PRIMARY KEY (protocol, entry_name)
                )
            """)
    finally:
        conn.close()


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
