"""Rows sent back to Wanted for a fresh scrape clear every release field
(utilities/release_fields.py), and each reset is legal SQL on the real schema."""
import ast
import re
import sqlite3
from pathlib import Path

import database  # noqa: F401  (app import order)
from utilities.release_fields import CLEAR_RELEASE_SQL, RELEASE_FIELDS

ROOT = Path(__file__).resolve().parent.parent.parent
RESET_SITES = [
    'routes/database_routes/bulk_actions.py', 'routes/database_routes/item_actions.py',
    'utilities/junk_symlink_audit.py', 'routes/debug_routes/duplicates.py',
    'routes/debug_routes/symlink_convert.py', 'routes/debug_routes/item_actions.py',
    'routes/debrid_manager/reconcile.py',
]


def _real_schema(tmp_path, monkeypatch):
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    from database.schema_management import create_tables, migrate_schema
    create_tables()
    migrate_schema()
    conn = sqlite3.connect(tmp_path / 'media_items.db')
    conn.row_factory = sqlite3.Row
    return conn


def test_release_fields_exist_in_media_items(tmp_path, monkeypatch):
    conn = _real_schema(tmp_path, monkeypatch)
    columns = {row[1] for row in conn.execute('PRAGMA table_info(media_items)')}
    assert set(RELEASE_FIELDS) <= columns
    conn.execute(f"UPDATE media_items SET state = 'Wanted', {CLEAR_RELEASE_SQL} WHERE id = 1")


def test_junk_audit_reset_clears_the_release_and_says_why(tmp_path, monkeypatch):
    conn = _real_schema(tmp_path, monkeypatch)
    values = {f: 'old' for f in RELEASE_FIELDS}
    conn.execute(
        f"INSERT INTO media_items (id, imdb_id, title, type, state, version, collected_at, {', '.join(values)}) "
        f"VALUES (1, 'tt1', 'Movie', 'movie', 'Collected', '1080p', '2026-01-01', {', '.join('?' * len(values))})",
        list(values.values()))
    from utilities.junk_symlink_audit import reset_item_to_wanted
    reset_item_to_wanted(conn, 1, 'Old.Release', '1080p')
    row = conn.execute('SELECT * FROM media_items WHERE id = 1').fetchone()
    assert row['state'] == 'Wanted'
    assert all(row[f] is None for f in RELEASE_FIELDS), {f: row[f] for f in RELEASE_FIELDS if row[f] is not None}
    assert row['collected_at'] is None
    reason = conn.execute("SELECT reason FROM item_state_history WHERE item_id = 1 AND new_state = 'Wanted'").fetchone()
    assert reason[0] == 'junk symlink audit: rescrape'


def _sql_strings(path):
    tree = ast.parse((ROOT / path).read_text(encoding='utf-8'))
    # The pieces of an f-string are Constant nodes too: only whole strings count
    pieces = {id(v) for node in ast.walk(tree) if isinstance(node, ast.JoinedStr) for v in node.values}
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in pieces:
            yield node.value
        elif isinstance(node, ast.JoinedStr):
            yield ''.join(v.value if isinstance(v, ast.Constant) else '{CLEAR_RELEASE_SQL}'
                          if 'CLEAR_RELEASE_SQL' in ast.unparse(v) else '{x}' for v in node.values)


def test_every_fresh_scrape_reset_clears_the_release_once():
    for path in RESET_SITES:
        resets = [s for s in _sql_strings(path) if re.search(r"state\s*=\s*'Wanted'", s) and 'UPDATE media_items' in s]
        assert resets, path
        for sql in resets:
            assert '{CLEAR_RELEASE_SQL}' in sql, f"{path}: a Wanted reset without CLEAR_RELEASE_SQL"
            set_clause = re.split(r'\bWHERE\b', sql.split('SET', 1)[1])[0]
            columns = [c.split('=')[0].strip() for c in set_clause.split(',') if '=' in c]
            assert not set(columns) & set(RELEASE_FIELDS), f"{path}: sets a release field CLEAR_RELEASE_SQL clears"
            assert len(columns) == len(set(columns)), f"{path}: a column set twice"


def test_replacement_reset_clears_the_release_and_remembers_it(tmp_path, monkeypatch):
    """move_to_wanted_for_replacement (repairs, Replace, Plex reported issues):
    every release field cleared, the old release kept in replaced_files and
    its magnet in excluded_release_id for the next scrape."""
    import json
    conn = _real_schema(tmp_path, monkeypatch)
    values = {f: f'old-{f}' for f in RELEASE_FIELDS}
    conn.execute(
        f"INSERT INTO media_items (id, imdb_id, title, type, state, version, collected_at, {', '.join(values)}) "
        f"VALUES (1, 'tt1', 'Movie', 'movie', 'Collected', '1080p*', '2026-01-01', {', '.join('?' * len(values))})",
        list(values.values()))
    from database.database_writing import move_to_wanted_for_replacement
    assert move_to_wanted_for_replacement(conn.cursor(), 'id = ?', [1]) == 1
    row = conn.execute('SELECT * FROM media_items WHERE id = 1').fetchone()
    assert row['state'] == 'Wanted' and row['version'] == '1080p'
    assert all(row[f] is None for f in RELEASE_FIELDS), {f: row[f] for f in RELEASE_FIELDS if row[f] is not None}
    assert row['excluded_release_id'] == 'old-filled_by_magnet'
    # The release by name too, so another indexer's copy of it is skipped as well.
    assert json.loads(row['excluded_release_names']) == [
        values[f] for f in ('filled_by_file', 'original_scraped_torrent_title', 'filled_by_title') if f in values]
    saved = json.loads(row['replaced_files'])
    assert saved[0]['filled_by_torrent_id'] == 'old-filled_by_torrent_id'
    assert saved[0]['debrid_folder_name'] == 'old-debrid_folder_name'


def test_send_back_for_replacement_records_why(tmp_path, monkeypatch):
    # move_to_wanted_for_replacement (repair, Replace, Plex reported issues) is raw SQL:
    # the history row the trigger writes must still get the caller's reason.
    from database.database_writing import move_to_wanted_for_replacement
    from database.state_history import state_change_reason
    conn = _real_schema(tmp_path, monkeypatch)
    conn.execute("INSERT INTO media_items (id, imdb_id, type, title, state, version, filled_by_torrent_id, "
                 "location_on_disk) VALUES (7, 'tt1', 'movie', 'M', 'Collected', '1080p', 'abc', '/x.mkv')")
    with state_change_reason('repair: missing usenet articles'):
        assert move_to_wanted_for_replacement(conn.cursor(), 'id = ?', [7]) == 1
    row = conn.execute("SELECT new_state, reason FROM item_state_history WHERE item_id = 7 "
                       "ORDER BY id DESC LIMIT 1").fetchone()
    assert row['new_state'] == 'Wanted'
    assert row['reason'].endswith('repair: missing usenet articles')


def test_generic_item_update_records_who_changed_the_state(tmp_path, monkeypatch):
    # update_media_item is how the symlink-mode collect (local_library_scan) sets Collected
    from database.database_writing import update_media_item
    conn = _real_schema(tmp_path, monkeypatch)
    conn.execute("INSERT INTO media_items (id, imdb_id, type, title, state, version) "
                 "VALUES (8, 'tt1', 'movie', 'M', 'Checking', '1080p')")
    conn.commit()
    assert update_media_item(8, state='Collected')
    row = conn.execute("SELECT new_state, reason FROM item_state_history WHERE item_id = 8 "
                       "ORDER BY id DESC LIMIT 1").fetchone()
    assert row['new_state'] == 'Collected'
    assert row['reason'] and 'test_release_fields_reset' in row['reason']
