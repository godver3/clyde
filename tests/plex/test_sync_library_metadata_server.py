"""task_sync_library_metadata uses the media server the overlays use.

It read a 'Jellyfin' settings section nothing writes, so Jellyfin/Emby setups
(Debug.emby_jellyfin_url / emby_jellyfin_token) were skipped as unconfigured,
and it took manager.plex, which is None in Jellyfin mode.
"""
from unittest import mock

import database  # noqa: F401  (app import order)
from queues.runner.plex_tasks import PlexTasks

SETTINGS = {('Plex', 'url'): '', ('Plex', 'token'): '',
            ('Debug', 'emby_jellyfin_url'): 'http://jf:8096/', ('Debug', 'emby_jellyfin_token'): 'jf-token'}


def _run(jellyfin_mode):
    created = {}

    class FakeManager:
        def __init__(self, _db, url, token):
            created['args'] = (url, token)
            self.client = mock.Mock(name='client')
            self.plex = None if jellyfin_mode else self.client

    def get_setting(section, key, default=None, **_):
        return SETTINGS.get((section, key), default)

    with mock.patch('utilities.settings.get_setting', side_effect=get_setting), \
            mock.patch('overlays.utils.get_setting', side_effect=get_setting), \
            mock.patch('overlays.utils.is_jellyfin_mode', return_value=jellyfin_mode), \
            mock.patch('overlays.overlay_manager.OverlayManager', FakeManager), \
            mock.patch('database.core.get_db_connection') as conn:
        conn.return_value.cursor.return_value.fetchall.return_value = []
        PlexTasks.task_sync_library_metadata(None)
    return created


def test_jellyfin_setup_is_synced_with_its_own_url_and_token():
    assert _run(jellyfin_mode=True)['args'] == ('http://jf:8096', 'jf-token')


def test_plex_setup_without_plex_settings_is_skipped():
    assert _run(jellyfin_mode=False) == {}
