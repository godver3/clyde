"""Clyde keeps one Plex client identity across container recreates.

plexapi's default identifier is the MAC address and its device name the
hostname; in Docker both change when the container is recreated, and the server
owner got "<user> used a new device to access your server: a7f476ca3afc (Linux)"
after every update (Discord, 2026-12-05).
"""
import os
import tempfile
import unittest
from unittest import mock

import plexapi
import plexapi.myplex

from utilities import plex_identity


class PlexIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {'USER_CONFIG': self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        saved = (plexapi.X_PLEX_IDENTIFIER, plexapi.X_PLEX_DEVICE_NAME, plexapi.X_PLEX_PRODUCT,
                 plexapi.myplex.X_PLEX_IDENTIFIER, dict(plexapi.BASE_HEADERS))

        def restore():
            (plexapi.X_PLEX_IDENTIFIER, plexapi.X_PLEX_DEVICE_NAME, plexapi.X_PLEX_PRODUCT,
             plexapi.myplex.X_PLEX_IDENTIFIER, headers) = saved
            plexapi.BASE_HEADERS.clear()
            plexapi.BASE_HEADERS.update(headers)
        self.addCleanup(restore)

    def test_identity_is_created_once_and_reused(self):
        first = plex_identity.apply()
        self.assertTrue(first.startswith('clyde-'))
        with open(os.path.join(self.tmp.name, plex_identity.IDENTIFIER_FILE)) as f:
            self.assertEqual(f.read().strip(), first)
        self.assertEqual(plex_identity.apply(), first)

    def test_plexapi_headers_are_updated_in_place(self):
        headers = plexapi.BASE_HEADERS  # server.py/myplex.py hold this same dict
        identifier = plex_identity.apply()
        self.assertIs(plexapi.BASE_HEADERS, headers)
        self.assertEqual(headers['X-Plex-Client-Identifier'], identifier)
        self.assertEqual(headers['X-Plex-Device-Name'], 'Clyde')
        self.assertEqual(headers['X-Plex-Product'], 'Clyde')
        self.assertEqual(plexapi.myplex.X_PLEX_IDENTIFIER, identifier)
        from plexapi import server
        self.assertEqual(server.BASE_HEADERS['X-Plex-Client-Identifier'], identifier)

    def test_existing_file_wins(self):
        with open(os.path.join(self.tmp.name, plex_identity.IDENTIFIER_FILE), 'w') as f:
            f.write('clyde-abc123\n')
        self.assertEqual(plex_identity.apply(), 'clyde-abc123')

    def test_unwritable_config_still_applies_an_identity(self):
        with mock.patch('os.replace', side_effect=OSError('read-only')):
            identifier = plex_identity.apply()
        self.assertEqual(plexapi.BASE_HEADERS['X-Plex-Client-Identifier'], identifier)


if __name__ == '__main__':
    unittest.main()
