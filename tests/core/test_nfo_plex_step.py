"""Set up Plex agent: the library goes on the NFO agent before the
chosen-order shows are re-read (routes/nfo_routes.py)."""
import unittest
from unittest import mock

import database  # noqa: F401 - app import order

class SetUpPlexAgentOrderTests(unittest.TestCase):
    """Live 2026-11-30: the chosen-order shows were numbered by TMDB and
    refreshed while the library was still on plain Plex Series, so they showed
    TMDB's episodes ("Episode 1" for seasons TMDB doesn't have) until the
    library refresh reached them. The library must switch first."""

    def _calls(self, run):
        calls = []
        with mock.patch('utilities.plex_nfo_agent.apply',
                        side_effect=lambda refresh=True, plex=None: calls.append('apply') or {'group_id': 9}), \
                mock.patch('utilities.plex_order_metadata.release_all_for_nfo',
                           side_effect=lambda plex=None: calls.append('release') or 2):
            result = run()
        return calls, result

    def test_turning_nfo_files_on(self):
        from routes import nfo_routes
        from utilities import nfo_writer
        with mock.patch.object(nfo_routes, '_media_server_is_plex', return_value=True), \
                mock.patch.object(nfo_writer, 'switch_plex_agent', return_value=True), \
                mock.patch.object(nfo_writer, '_set_job') as job:
            calls, _ = self._calls(lambda: nfo_routes._plex_step('apply'))
        self.assertEqual(calls, ['apply', 'release'])
        self.assertEqual(job.call_args.kwargs['plex']['released_shows'], 2)

    def test_set_up_plex_agent_button(self):
        from flask import Flask
        from routes import nfo_routes
        app = Flask(__name__)
        app.register_blueprint(nfo_routes.nfo_bp, url_prefix='/nfo')
        with mock.patch('routes.models.is_user_system_enabled', return_value=False):
            calls, r = self._calls(lambda: app.test_client().post('/nfo/api/plex/apply', json={}))
        self.assertEqual((r.status_code, calls), (200, ['apply', 'release']))
