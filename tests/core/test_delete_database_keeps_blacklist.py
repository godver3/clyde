"""Debug → Delete database with "retain blacklisted": media_items keeps its
state-history triggers while every other table is dropped, so the history
table must exist again before the non-blacklisted rows are deleted."""
import sqlite3
from unittest import mock

from database.state_history import ensure_state_history


def test_retain_blacklist_delete_survives_state_history_triggers(tmp_path, monkeypatch):
    db_path = tmp_path / 'media_items.db'
    setup = sqlite3.connect(db_path)
    setup.execute('CREATE TABLE media_items (id INTEGER PRIMARY KEY, state TEXT, version TEXT, '
                  'blacklisted_date TEXT)')
    ensure_state_history(setup)
    setup.execute("INSERT INTO media_items (id, state, blacklisted_date) VALUES (1, 'Blacklisted', '2026-01-01')")
    setup.execute("INSERT INTO media_items (id, state) VALUES (2, 'Collected')")
    setup.commit()
    setup.close()

    def connect():
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        return conn

    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    from flask import Flask
    import database
    import routes.models as models
    from routes.debug_routes import debug_bp
    app = Flask(__name__)
    app.register_blueprint(debug_bp, url_prefix='/debug')
    with mock.patch.object(models, 'is_user_system_enabled', return_value=False), \
            mock.patch.object(database, 'get_db_connection', side_effect=connect), \
            mock.patch('database.schema_management.verify_database'), \
            mock.patch('cli_battery.app.database.init_db'):
        data = app.test_client().post('/debug/delete_database', data={
            'confirm_delete': 'DELETE', 'retain_blacklist': 'on'}).get_json()

    assert data['success'], data
    check = sqlite3.connect(db_path)
    assert [r[0] for r in check.execute('SELECT id FROM media_items')] == [1]
    check.close()
