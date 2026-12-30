"""A renumbered episode's subtitle sidecars follow its video under the new
name (utilities/local_library_scan.move_sidecar_subtitles). Live 2026-11-30:
Fawlty Towers S02E01-06 -> S01E07-12 (absolute order) moved every subtitle in
the old folder but kept the old names, so Plex no longer paired them."""
import os
import sqlite3
import tempfile
from unittest import mock

import database  # noqa: F401 - app import order

from database import subtitle_history
from utilities.local_library_scan import move_sidecar_subtitles


class _Conn:
    def __init__(self, conn):
        self._c = conn

    def __getattr__(self, name):
        return getattr(self._c, name)

    def close(self):
        pass


def _touch(path, text='x'):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as f:
        f.write(text)


def test_own_sidecars_renamed_others_left_and_history_follows(monkeypatch):
    root = tempfile.mkdtemp()
    old = os.path.join(root, 'Show {imdb-tt1}', 'Season 02', 'Show - S02E01 - Pilot.mkv')
    new = os.path.join(root, 'Show', 'Season 01', 'Show - S01E07 - Pilot - tt1 - 1080p.mkv')
    old_dir = os.path.dirname(old)
    _touch(os.path.join(old_dir, 'Show - S02E01 - Pilot.en.srt'))
    _touch(os.path.join(old_dir, 'Show - S02E01 - Pilot.en.hi.srt'))
    _touch(os.path.join(old_dir, 'Show - S02E01 - Pilot.nfo'))          # not a subtitle
    _touch(os.path.join(old_dir, 'Show - S02E02 - Other.en.srt'))       # another episode's
    _touch(os.path.join(old_dir, 'Show - S02E01 - Pilot Part 2.en.srt'))  # same prefix, other stem

    conn = _Conn(sqlite3.connect(':memory:'))
    monkeypatch.setattr(subtitle_history, '_ready', False)
    with mock.patch.object(subtitle_history, 'get_db_connection', return_value=conn):
        subtitle_history.record(1, 'Show', 'en', 'p', 1, 1, [], 'r', 'srt', 'sidecar',
                                os.path.join(old_dir, 'Show - S02E01 - Pilot.en.srt'), 'auto')
        assert move_sidecar_subtitles(old, new) == 2
        new_dir = os.path.dirname(new)
        assert sorted(os.listdir(new_dir)) == ['Show - S01E07 - Pilot - tt1 - 1080p.en.hi.srt',
                                               'Show - S01E07 - Pilot - tt1 - 1080p.en.srt']
        assert sorted(os.listdir(old_dir)) == ['Show - S02E01 - Pilot Part 2.en.srt', 'Show - S02E01 - Pilot.nfo',
                                               'Show - S02E02 - Other.en.srt']
        assert subtitle_history.is_clyde_path(os.path.join(new_dir, 'Show - S01E07 - Pilot - tt1 - 1080p.en.srt'))


def test_existing_target_is_never_overwritten():
    root = tempfile.mkdtemp()
    old = os.path.join(root, 'S', 'Season 01', 'S - S01E02.mkv')
    new = os.path.join(root, 'S', 'Season 01', 'S - S01E03.mkv')
    _touch(os.path.join(root, 'S', 'Season 01', 'S - S01E02.en.srt'), 'old')
    _touch(os.path.join(root, 'S', 'Season 01', 'S - S01E03.en.srt'), 'kept')
    assert move_sidecar_subtitles(old, new) == 0
    with open(os.path.join(root, 'S', 'Season 01', 'S - S01E03.en.srt')) as f:
        assert f.read() == 'kept'
    assert os.path.exists(os.path.join(root, 'S', 'Season 01', 'S - S01E02.en.srt'))


def test_same_path_is_a_no_op():
    root = tempfile.mkdtemp()
    video = os.path.join(root, 'S', 'S - S01E01.mkv')
    _touch(os.path.join(root, 'S', 'S - S01E01.en.srt'))
    assert move_sidecar_subtitles(video, video) == 0
