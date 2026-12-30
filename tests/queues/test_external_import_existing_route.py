"""File Management > "Import what's already on the mount" endpoints."""
import threading
from unittest import mock

import database  # noqa: F401  (app import order; routes first is circular)


def _client():
    from flask import Flask
    import database  # noqa: F401  (app import order; routes first is circular)
    from routes.debug_routes import debug_bp
    app = Flask(__name__)
    app.register_blueprint(debug_bp, url_prefix='/debug')
    return app.test_client()


def test_post_runs_the_scan_with_existing_content_and_get_reports_it():
    import routes.models as models
    from routes.debug_routes import rclone_scan as rs
    done = threading.Event()
    calls = []

    def fake_scan(include_existing=False):
        calls.append(include_existing)
        done.set()
        return {'imported': 3, 'failed': 0}

    client = _client()
    with mock.patch.object(models, 'is_user_system_enabled', return_value=False), \
         mock.patch('utilities.external_mount_scan.scan_mount_for_external_adds', side_effect=fake_scan), \
         mock.patch.dict(rs._existing_import, {'running': False, 'summary': None}):
        r = client.post('/debug/api/external_scan/import_existing')
        assert r.status_code == 202
        assert done.wait(5)
        for _ in range(50):
            status = client.get('/debug/api/external_scan/import_existing').get_json()
            if not status['running']:
                break
            threading.Event().wait(0.05)
        assert calls == [True]
        assert status['summary'] == {'imported': 3, 'failed': 0}


def test_second_post_while_running_is_refused():
    import routes.models as models
    from routes.debug_routes import rclone_scan as rs
    client = _client()
    with mock.patch.object(models, 'is_user_system_enabled', return_value=False), \
         mock.patch.dict(rs._existing_import, {'running': True}):
        r = client.post('/debug/api/external_scan/import_existing')
    assert r.status_code == 409
