"""Bulk import ("Import what's already on the mount"): scans and notifications."""
from unittest import mock

import database  # noqa: F401  (app import order)
from routes.debug_routes import rclone_scan as rs


def test_few_folders_are_scanned_as_they_are():
    folders = ['/sym/Movies/A (2001)', '/sym/Movies/B (2002)']
    assert rs.coalesce_scan_folders(folders, limit=25, min_depth=2) == folders


def test_many_folders_collapse_to_the_library_folder():
    folders = [f'/sym/Movies/M{i} (2001)' for i in range(100)] + \
              [f'/sym/TV Shows/S{i}/Season 01' for i in range(100)]
    assert rs.coalesce_scan_folders(folders, limit=25, min_depth=2) == ['/sym/Movies', '/sym/TV Shows']


def test_never_climbs_above_the_floor():
    folders = [f'/sym/Movies/M{i}' for i in range(30)] + [f'/sym/TV Shows/S{i}' for i in range(30)]
    out = rs.coalesce_scan_folders(folders, limit=1, min_depth=2)
    assert out == ['/sym/Movies', '/sym/TV Shows'], 'over the limit, but /sym is above every library'


def test_nested_folders_are_covered_by_their_parent():
    assert rs.coalesce_scan_folders(['/sym/Movies', '/sym/Movies/A'], limit=25) == ['/sym/Movies']


def test_floor_counts_the_enabled_organising_folders():
    settings = {'symlink_organize_by_type': True, 'symlink_organize_by_resolution': True,
                'symlink_organize_by_version': False}
    with mock.patch.object(rs, 'get_setting', side_effect=lambda s, k, d=None: settings.get(k, d)):
        assert rs.symlink_scan_floor('/mnt/symlinked') == 4


def test_flush_sends_coalesced_scans_by_type_and_no_notifications():
    deferred = {
        'scans': [{'location_on_disk': f'/sym/Movies/M{i} (2001)/m.mkv', 'type': 'movie'} for i in range(40)]
                 + [{'location_on_disk': '/sym/TV Shows/S/Season 01/e.mkv', 'type': 'episode'}],
        'notifications': [{'title': f'M{i}'} for i in range(40)],
    }
    with mock.patch.object(rs, '_flush_plex_scans') as scans, \
         mock.patch.object(rs, 'send_notifications') as notify:
        out = rs.flush_deferred_imports(deferred, 't', min_depth=2)
    sent = scans.call_args[0][0]
    assert sorted((i['full_path'], i['type']) for i in sent) == [
        ('/sym/Movies', 'movie'), ('/sym/TV Shows/S/Season 01', 'episode')]
    notify.assert_not_called()
    assert out == {'scans': 2, 'collected': 40}


def test_hand_off_defers_or_sends():
    deferred = {}
    scans, notes = [{'a': 1}], [{'b': 2}]
    with mock.patch.object(rs, '_flush_imported') as flush:
        rs._hand_off_imported(scans, notes, 't', deferred)
        flush.assert_not_called()
        assert deferred == {'scans': [{'a': 1}], 'notifications': [{'b': 2}]}
        assert scans == [] and notes == []
        rs._hand_off_imported([{'c': 3}], [], 't', None)
        flush.assert_called_once()


def test_stop_endpoint():
    from flask import Flask
    import routes.models as models
    from routes.debug_routes import debug_bp
    app = Flask(__name__)
    app.register_blueprint(debug_bp, url_prefix='/debug')
    client = app.test_client()
    with mock.patch.object(models, 'is_user_system_enabled', return_value=False), \
         mock.patch('utilities.external_mount_scan.request_stop') as stop:
        with mock.patch.dict(rs._existing_import, {'running': False}):
            assert client.post('/debug/api/external_scan/import_existing/stop').status_code == 409
        with mock.patch.dict(rs._existing_import, {'running': True}):
            assert client.post('/debug/api/external_scan/import_existing/stop').status_code == 200
    stop.assert_called_once()
