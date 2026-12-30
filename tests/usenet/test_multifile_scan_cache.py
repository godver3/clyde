import logging
import os
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.usenet.test_prefer_largest_nzb_source import lls  # noqa: F401 (shared fixture)


def test_multifile_listing_reuses_scandir_and_refreshes_after_ttl(lls, tmp_path, monkeypatch):
    folder = str(tmp_path)
    first = tmp_path / 'Show.S01E01.mkv'
    second = tmp_path / 'Show.S01E02.MP4'
    linked = tmp_path / 'Show.S01E01.alternate.mkv'
    first.touch()
    second.touch()
    linked.symlink_to(first)
    (tmp_path / 'directory.mkv').mkdir()
    (tmp_path / 'notes.txt').touch()
    (tmp_path / 'broken.mkv').symlink_to(tmp_path / 'missing')
    expected = {str(first), str(second), str(linked)}
    clock = Mock(return_value=100.0)
    monkeypatch.setattr(lls, 'time', SimpleNamespace(monotonic=clock))

    with patch.object(lls.os, 'scandir', wraps=os.scandir) as scandir, \
            patch.object(lls.os, 'listdir', side_effect=AssertionError('unexpected listdir')) as listdir, \
            patch.object(lls.os.path, 'isfile', side_effect=AssertionError('unexpected isfile')) as isfile:
        listing = lls._find_all_video_files_in_folder(folder, str(first))
        assert set(listing) == expected
        listing.clear()
        assert set(lls._find_all_video_files_in_folder(folder, str(second))) == expected

        notes = str(tmp_path / 'notes.txt')
        assert set(lls._find_all_video_files_in_folder(folder, notes)) == expected | {notes}
        assert set(lls._find_all_video_files_in_folder(folder, str(first))) == expected
        scandir.assert_called_once_with(folder)

        second.unlink()
        clock.return_value += lls._VIDEO_FOLDER_CACHE_TTL
        assert set(lls._find_all_video_files_in_folder(folder, str(first))) == expected - {str(second)}
        assert scandir.call_count == 2
        listdir.assert_not_called()
        isfile.assert_not_called()


def test_multifile_listing_refreshes_for_new_primary_and_finds_alternate(lls, tmp_path, monkeypatch):
    folder = str(tmp_path)
    first = tmp_path / 'Show.S01E01.mkv'
    second = tmp_path / 'Show.S01E02.MKV'
    alternate = tmp_path / 'Show.S01E02.Proper.mkv'
    first.touch()
    monkeypatch.setattr(lls, 'time', SimpleNamespace(monotonic=lambda: 100.0))

    with patch.object(lls.os, 'scandir', wraps=os.scandir) as scandir:
        assert lls._find_all_video_files_in_folder(folder, str(first)) == [str(first)]
        second.touch()
        alternate.touch()

        expected = {str(first), str(second), str(alternate)}
        assert set(lls._find_all_video_files_in_folder(folder, str(second))) == expected
        assert set(lls._find_all_video_files_in_folder(folder, str(second))) == expected
        assert scandir.call_count == 2


def test_multifile_episode_numbers_preserve_zero(lls, monkeypatch):
    parsed = {
        'Show.S00E05.mkv': {'season': 0, 'seasons': [1], 'episode': None, 'episodes': [5]},
        'Show.S02E00.mkv': {'seasons': [2], 'episode': 0, 'episodes': [1]},
        'Show.S00E00.mkv': {'season': None, 'seasons': [0], 'episodes': [0]},
    }
    monkeypatch.setattr(lls, 'parse_with_ptt', parsed.__getitem__)

    assert lls._multifile_episode_numbers('Show.S00E05.mkv') == (0, 5)
    assert lls._multifile_episode_numbers('Show.S02E00.mkv') == (2, 0)
    assert lls._multifile_episode_numbers('Show.S00E00.mkv') == (0, 0)


def test_multifile_failed_listing_is_retried(lls, tmp_path):
    folder = str(tmp_path)
    first = tmp_path / 'Show.S01E01.mkv'
    second = tmp_path / 'Show.S01E02.mkv'
    first.touch()
    second.touch()
    scan = os.scandir
    with patch.object(lls.os, 'scandir', side_effect=[OSError('mount unavailable'), scan(folder)]) as scandir:
        assert lls._find_all_video_files_in_folder(folder, str(first)) == [str(first)]
        assert set(lls._find_all_video_files_in_folder(folder, str(second))) == {str(first), str(second)}
    assert scandir.call_count == 2


def test_checking_multifile_siblings_reuse_listing_and_parses(lls, tmp_path, monkeypatch, caplog):
    folder = tmp_path / 'Pack'
    folder.mkdir()
    first, second, alternate = 'Show.S01E01.mkv', 'Show.S01E02.mkv', 'Show.S01E01.Proper.mkv'
    sample = 'Show.S01E01.Sample.mkv'
    unparsed = [f'Show.{episode:04d}.mkv' for episode in range(1, 1325)]
    for filename in [first, second, alternate, sample, *unparsed]:
        (folder / filename).touch()

    parsed = {
        first: {'season': 1, 'episode': 1},
        second: {'season': 1, 'episode': 2},
        alternate: {'seasons': ['1'], 'episodes': ['1']},
    }
    parser = Mock(side_effect=lambda filename: parsed.get(filename, {'episodes': [100]}))
    monkeypatch.setattr(lls, 'parse_with_ptt', parser)
    monkeypatch.setattr(lls, 'get_setting', lambda section, key, default=None: (
        str(tmp_path) if key == 'original_files_path' else default))
    monkeypatch.setattr(sys.modules['utilities.settings'], 'get_upgrade_max_release_age_days', lambda: 0, raising=False)
    monkeypatch.setitem(sys.modules, 'utilities.mount_debrid', SimpleNamespace(folder_for=lambda *_: folder.name))
    connection = Mock()
    connection.execute.return_value.fetchone.return_value = None
    monkeypatch.setitem(sys.modules, 'database.core', SimpleNamespace(get_db_connection=lambda: connection))
    symlink_path = Mock(side_effect=lambda item, source, **kwargs: str(tmp_path / 'library' / item['filled_by_file']))
    make_link = Mock(return_value=True)
    monkeypatch.setattr(lls, 'get_symlink_path', symlink_path)
    monkeypatch.setattr(lls, 'create_symlink', make_link)

    caplog.set_level(logging.DEBUG)
    with patch.object(lls.os, 'scandir', wraps=os.scandir) as scandir:
        for episode, filename in enumerate([first, second], 1):
            assert lls.check_local_file_for_item({
                'id': episode, 'type': 'episode', 'title': 'Show', 'season_number': 1,
                'episode_number': episode, 'filled_by_file': filename, 'filled_by_torrent_id': 'pack',
                'debrid_folder_name': folder.name, 'original_collected_at': '2026-01-01',
            })
    scandir.assert_called_once_with(str(folder))
    assert [call.args[0] for call in make_link.call_args_list] == [str(folder / f) for f in [first, alternate, second]]
    alternate_item = symlink_path.call_args_list[1].args[0]
    assert (alternate_item['season_number'], alternate_item['episode_number']) == (1, 1)
    assert parser.call_count == len(unparsed) + 3
    assert {call.args[0] for call in parser.call_args_list} == {*unparsed, first, second, alternate}

    notices = [r for r in caplog.records if r.getMessage().startswith('[MultiFile] Could not parse episode info')]
    assert [(r.levelno, *r.args[:2], len(r.args[2])) for r in notices] == [
        (logging.INFO, 1324, 1, 5), (logging.INFO, 1324, 2, 5),
    ]
    listings = [r for r in caplog.records if '1328 video file(s) in folder' in r.getMessage()]
    assert [r.getMessage() for r in listings] == [f'[MultiFile] Found 1328 video file(s) in folder {folder}']
    preview = [r for r in caplog.records if 'video names in folder' in r.getMessage()]
    assert len(preview) == 1 and preview[0].levelno == logging.DEBUG and len(preview[0].args[-1]) == 5
