"""One-time Plex snapshot offer before Plex drops TheTVDB (routes/nfo_routes.py)."""
import os
import tempfile
import unittest
from datetime import date
from unittest import mock

import database  # noqa: F401 - app import order

from flask import Flask

from routes import nfo_routes as nr
from utilities import nfo_writer as nw
from utilities import plex_snapshot as ps

BEFORE, AFTER = date(2026, 12, 1), date(2026, 12, 4)


class SnapshotPromptTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.settings = {('File Management', 'plex_url_for_symlink'): 'http://plex:32400',
                         ('File Management', 'plex_token_for_symlink'): 'tok'}
        self.snaps = []
        for p in (mock.patch.dict(os.environ, {'USER_DB_CONTENT': self.tmp}),
                  mock.patch.object(nw, 'symlinked_mode', return_value=True),
                  mock.patch.object(nr, '_media_server_is_plex', return_value=True),
                  mock.patch.object(nr, 'get_setting', side_effect=lambda s, k, d=None: self.settings.get((s, k), d)),
                  mock.patch.object(ps, 'in_use', return_value=None),
                  mock.patch.object(ps, 'snapshots', side_effect=lambda: self.snaps),
                  mock.patch('routes.models.is_user_system_enabled', return_value=False)):
            p.start()
            self.addCleanup(p.stop)

    def test_offered_before_the_change_until_answered(self):
        self.assertTrue(nr.snapshot_prompt_wanted(BEFORE))
        self.assertTrue(nr.snapshot_prompt_wanted(date(2026, 12, 3)))
        nr._save_prompt_state(answer='never')
        self.assertFalse(nr.snapshot_prompt_wanted(BEFORE))

    def test_not_after_the_change(self):
        self.assertFalse(nr.snapshot_prompt_wanted(AFTER))

    def test_not_when_a_snapshot_exists(self):
        self.snaps = [{'id': 1}]
        self.assertFalse(nr.snapshot_prompt_wanted(BEFORE))

    def test_not_without_plex_or_symlinks(self):
        del self.settings[('File Management', 'plex_token_for_symlink')]
        self.assertFalse(nr.snapshot_prompt_wanted(BEFORE))
        self.settings[('File Management', 'plex_token_for_symlink')] = 'tok'
        with mock.patch.object(nw, 'symlinked_mode', return_value=False):
            self.assertFalse(nr.snapshot_prompt_wanted(BEFORE))
        with mock.patch.object(nr, '_media_server_is_plex', return_value=False):
            self.assertFalse(nr.snapshot_prompt_wanted(BEFORE))

    def _post(self, answer, take_ok=True):
        app = Flask(__name__)
        app.register_blueprint(nr.nfo_bp, url_prefix='/nfo')
        with mock.patch.object(ps, 'take', return_value=take_ok) as take, \
                mock.patch.object(nr, '_busy', return_value=False):
            r = app.test_client().post(f'/nfo/api/snapshot-prompt/{answer}', json={})
        return r, take

    def test_take_starts_a_snapshot_with_nfo_files_and_stops_asking(self):
        r, take = self._post('take')
        self.assertEqual(r.status_code, 200)
        take.assert_called_once_with(write=True)
        self.assertEqual(nr._prompt_state()['answer'], 'take')

    def test_take_that_could_not_start_keeps_asking(self):
        r, _take = self._post('take', take_ok=False)
        self.assertEqual(r.status_code, 409)
        self.assertNotIn('answer', nr._prompt_state())

    def test_never(self):
        r, take = self._post('never')
        self.assertEqual(r.status_code, 200)
        take.assert_not_called()
        self.assertEqual(nr._prompt_state()['answer'], 'never')
