"""Redundant media_items indexes are not created, are dropped on existing DBs, and queries still use an index."""
import database  # noqa: F401  (app import order)
from database.migrations import REDUNDANT_MEDIA_ITEMS_INDEXES, drop_redundant_media_items_indexes


def _index_names(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='media_items'")}


def _plan(conn, sql, args=()):
    return ' | '.join(r[3] for r in conn.execute('EXPLAIN QUERY PLAN ' + sql, args))


def test_fresh_schema_has_no_redundant_indexes(app_db):
    conn = app_db()
    try:
        names = _index_names(conn)
        assert not names & set(REDUNDANT_MEDIA_ITEMS_INDEXES), names & set(REDUNDANT_MEDIA_ITEMS_INDEXES)
        # the wider indexes that replace them (and the two deliberately kept) exist
        for keep in ('idx_media_items_episode_lookup', 'idx_media_items_tmdb_state', 'idx_media_items_tmdb_type_ep_info',
                     'idx_media_items_state_title', 'idx_media_items_state_collected_at', 'idx_media_items_type_title',
                     'idx_media_items_type_state_imdb', 'idx_media_items_collected_at', 'idx_media_items_state_ghostlisted'):
            assert keep in names, keep
    finally:
        conn.close()


def test_migration_drops_existing_indexes_and_is_idempotent(app_db):
    conn = app_db()
    try:
        conn.execute('CREATE INDEX idx_media_items_imdb_id ON media_items(imdb_id)')
        conn.execute('CREATE INDEX idx_media_items_state ON media_items(state)')
        conn.commit()
    finally:
        conn.close()
    drop_redundant_media_items_indexes()
    drop_redundant_media_items_indexes()
    conn = app_db()
    try:
        assert not _index_names(conn) & set(REDUNDANT_MEDIA_ITEMS_INDEXES)
    finally:
        conn.close()


def test_representative_queries_still_use_an_index(app_db):
    conn = app_db()
    try:
        queries = [
            ("SELECT id FROM media_items WHERE imdb_id=?", ('tt1',)),
            ("SELECT id FROM media_items WHERE tmdb_id=?", ('1',)),
            ("SELECT id FROM media_items WHERE tmdb_id=? AND type='episode' AND season_number=? AND episode_number=?", ('1', 1, 1)),
            ("SELECT id FROM media_items WHERE state='Wanted' AND ghostlisted=0", ()),
            ("SELECT COUNT(DISTINCT imdb_id) FROM media_items WHERE state='Collected' AND type='movie'", ()),
            ("SELECT * FROM media_items ORDER BY collected_at DESC LIMIT 10", ()),
        ]
        for sql, args in queries:
            plan = _plan(conn, sql, args)
            assert 'INDEX' in plan, (sql, plan)
    finally:
        conn.close()
