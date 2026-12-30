"""media_items.ms_item_id has an index (overlay and Plex tasks look rows up by it)."""
import database  # noqa: F401  (app import order)
from database.migrations import add_search_performance_indexes


def test_ms_item_id_lookup_uses_partial_index(app_db):
    add_search_performance_indexes()
    add_search_performance_indexes()  # idempotent
    conn = app_db()
    try:
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'idx_media_items_ms_item_id'").fetchone()
        assert sql is not None
        assert 'WHERE ms_item_id IS NOT NULL' in sql[0]
        plan = conn.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM media_items WHERE ms_item_id = ? LIMIT 1", ('123',)
        ).fetchall()
        assert any('idx_media_items_ms_item_id' in str(tuple(r)) for r in plan), [tuple(r) for r in plan]
    finally:
        conn.close()
