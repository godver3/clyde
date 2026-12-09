"""Plex mode with a mount path Plex doesn't use (reported 2026-12-09, Unraid).

Clyde had Plex → Mounted file location = /media/mount/__all__ while Plex's
libraries sat on /movies-debrid/shows, /movies-debrid/movies (the same folder,
mounted at another path in each container). No library matched, so the scan
fell back to the "content folder" /media/mount/__all__: a path no library holds,
which Plex ignores, logged as "Plex accepted a scan" and put on the 10-minute
cooldown, so every other release's scan was skipped too. New items only showed
up from Plex's own periodic scans.
"""

import logging
import os
import tempfile
from unittest import mock

for _var in ('USER_CONFIG', 'USER_DB_CONTENT', 'USER_LOGS'):
    os.environ.setdefault(_var, tempfile.mkdtemp())

import database  # noqa: F401  (app import order)
import utilities.plex_functions as pf
from utilities.plex_functions import sections_scan
from tests._patching import patch_in_package

JOB = 'Pokémon Horizons (2023) - S01E40 - {imdb-tt26692417} - 1080p - (1080p.iP.WEB-DL.AAC2.0.x264-AndreMor)'


class _Section:
    def __init__(self, key, title, type_, locations):
        self.key, self.title, self.type, self.locations = key, title, type_, locations
        self.update = mock.Mock()


def _layout():
    root = tempfile.mkdtemp()
    for d in ('media/mount/__all__', 'movies-debrid/__all__', 'movies-debrid/shows'):
        os.makedirs(os.path.join(root, d, JOB))
    os.makedirs(os.path.join(root, 'movies-debrid/movies'))
    return root


def _scan(root, mount, mode):
    shows = _Section(2, 'TV Shows', 'show', [os.path.join(root, 'movies-debrid/shows')])
    movies = _Section(1, 'Movies', 'movie', [os.path.join(root, 'movies-debrid/movies')])
    server = mock.Mock()
    server.library.sections.return_value = [movies, shows]
    settings = {('File Management', 'plex_url_for_symlink'): 'http://plex:32400',
                ('File Management', 'plex_token_for_symlink'): 'tok',
                ('Plex', 'url'): 'http://plex:32400', ('Plex', 'token'): 'tok',
                ('File Management', 'plex_section_update_timeout'): 5,
                ('File Management', 'file_collection_management'): mode,
                ('Plex', 'mounted_file_location'): mount}
    item = {'full_path': os.path.join(mount, JOB), 'type': 'episode'}
    sections_scan._mount_hint_warned_at.clear()
    getter = lambda s, k, d='', **kw: settings.get((s, k), d if d is not None else '')
    with patch_in_package(pf, 'PlexServer', return_value=server), \
         patch_in_package(pf, 'get_setting', side_effect=getter), \
         mock.patch('utilities.path_utils.get_setting', side_effect=getter), \
         mock.patch.object(pf.time, 'sleep'):
        ok = pf.plex_update_item(item)
    return ok, item, shows


def test_plex_mode_wrong_mount_is_no_library_with_the_setting_to_change(caplog):
    root = _layout()
    with caplog.at_level(logging.WARNING):
        ok, item, shows = _scan(root, os.path.join(root, 'media/mount/__all__'), 'Plex')
    assert ok is False
    shows.update.assert_not_called()  # not the whole /media/mount/__all__
    assert item.get('_plex_scan_outcome') == 'no_library'
    hint = [r.getMessage() for r in caplog.records if 'Mounted file location' in r.getMessage()]
    assert len(hint) == 1
    assert repr(os.path.join(root, 'movies-debrid/__all__')) in hint[0]


def test_plex_mode_right_mount_scans_the_release_in_its_library():
    root = _layout()
    ok, item, shows = _scan(root, os.path.join(root, 'movies-debrid/__all__'), 'Plex')
    assert ok is True
    shows.update.assert_called_once_with(path=os.path.join(root, 'movies-debrid/shows', JOB))


def test_symlink_mode_keeps_the_content_folder_fallback():
    root = tempfile.mkdtemp()
    os.makedirs(os.path.join(root, 'symlinked/TV Shows/Show/Season 01'))
    shows = _Section(2, 'TV Shows', 'show', ['/elsewhere/tv'])
    server = mock.Mock()
    server.library.sections.return_value = [shows]
    settings = {('File Management', 'plex_url_for_symlink'): 'http://plex:32400',
                ('File Management', 'plex_token_for_symlink'): 'tok',
                ('File Management', 'plex_section_update_timeout'): 5,
                ('File Management', 'file_collection_management'): 'Symlinked/Local'}
    getter = lambda s, k, d='', **kw: settings.get((s, k), d if d is not None else '')
    with patch_in_package(pf, 'PlexServer', return_value=server), \
         patch_in_package(pf, 'get_setting', side_effect=getter), \
         mock.patch('utilities.path_utils.get_setting', side_effect=getter), \
         mock.patch.object(pf.time, 'sleep'):
        ok = pf.plex_update_item({'full_path': os.path.join(root, 'symlinked/TV Shows/Show/Season 01'),
                                  'type': 'episode'})
    assert ok is True
    shows.update.assert_called_once_with(path=os.path.join(root, 'symlinked/TV Shows'))


def test_hint_is_logged_once_an_hour(caplog):
    root = _layout()
    sections_scan._mount_hint_warned_at.clear()
    locs = [os.path.join(root, 'movies-debrid/shows')]
    mount = os.path.join(root, 'media/mount/__all__')
    with mock.patch.object(sections_scan, 'get_setting',
                           side_effect=lambda s, k, d='': mount if k == 'mounted_file_location' else d), \
         caplog.at_level(logging.WARNING):
        sections_scan.warn_plex_mode_no_library(os.path.join(mount, JOB), locs)
        sections_scan.warn_plex_mode_no_library(os.path.join(mount, 'other'), locs)
    assert len([r for r in caplog.records if 'Mounted file location' in r.getMessage()]) == 1


def test_suggestion_needs_the_folder_to_exist_here():
    root = _layout()
    locs = [os.path.join(root, 'movies-debrid/shows')]
    assert sections_scan.suggest_plex_mount_path(os.path.join(root, 'media/mount/__all__'), locs) \
        == os.path.join(root, 'movies-debrid/__all__')
    # Plex's path not mounted into Clyde: nothing to suggest
    assert sections_scan.suggest_plex_mount_path(os.path.join(root, 'media/mount/__all__'),
                                                 ['/not/mounted/shows']) is None
    # Already right: no suggestion
    assert sections_scan.suggest_plex_mount_path(os.path.join(root, 'movies-debrid/__all__'), locs) is None
