"""symlinked_files_verification has indexes for its lookup and pending-queue queries."""
import database  # noqa: F401  (app import order)
from database.schema_management import verify_database


def _plan(conn, sql, args=()):
    return ' | '.join(r[3] for r in conn.execute('EXPLAIN QUERY PLAN ' + sql, args))


def test_indexes_created_idempotently_and_used(app_db):
    verify_database()
    verify_database()  # idempotent
    conn = app_db()
    try:
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='symlinked_files_verification'")}
        assert {'idx_symlinked_files_verification_item_path', 'idx_symlinked_files_verification_status'} <= names
        plan = _plan(conn, "SELECT id FROM symlinked_files_verification WHERE media_item_id = ? AND full_path = ?", (1, '/x'))
        assert 'idx_symlinked_files_verification_item_path' in plan, plan
        plan = _plan(conn, "SELECT COUNT(*) FROM symlinked_files_verification WHERE verified = FALSE AND permanently_failed = FALSE")
        assert 'idx_symlinked_files_verification_status' in plan, plan
    finally:
        conn.close()
