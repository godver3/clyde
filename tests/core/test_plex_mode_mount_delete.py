"""Plex mode on the built-in mount: a delete takes the item's own file off the
mount, and a file picked again after a delete comes back."""
from unittest import mock

import pytest

from tests.core.test_delete_batch_calls import _make_manager, _nzb_items, _run_batch
from utilities import builtin_engine, deletion_manager as dm, mount_debrid


@pytest.fixture
def mount(monkeypatch, tmp_path):
    folder = tmp_path / 'clid' / '__all__' / 'Show.S01'
    folder.mkdir(parents=True)
    for n in (1, 2):
        (folder / f'Show.S01E0{n}.mkv').write_text('x')
    cfg = {'File Management': {'file_collection_management': 'Plex'},
           'Usenet Provider': {'enabled': True, 'provider': 'builtin'},
           'Built-in Mount': {'mount_path': str(tmp_path / 'clid')}}

    def get(section, key=None, default=None):
        s = cfg.get(section) or {}
        return s if key is None else s.get(key, default)
    monkeypatch.setattr(dm, 'get_setting', get)
    return folder, cfg, get


def test_finds_the_file_by_clydes_or_plexs_path(mount, tmp_path):
    folder, cfg, _ = mount
    f = str(folder / 'Show.S01E01.mkv')
    assert dm.builtin_mount_file(f) == f
    assert dm.builtin_mount_file('/data/tv/Show.S01/Show.S01E01.mkv') == f
    for miss in ('', None, 'Show.S01E01.mkv', '/data/Show.S01/other.mkv', '/data/../Show.S01E01.mkv'):
        assert dm.builtin_mount_file(miss) == ''
    cfg['Usenet Provider']['provider'] = 'cli_mount'
    assert dm.builtin_mount_file(f) == ''


def test_never_in_symlinked_mode(mount):
    folder, cfg, _ = mount
    cfg['File Management']['file_collection_management'] = 'Symlinked/Local'
    assert dm.builtin_mount_file(str(folder / 'Show.S01E01.mkv')) == ''


def test_allow_delete_follows_the_mode(mount):
    _, cfg, _ = mount
    with mock.patch.object(builtin_engine, 'resolve_token', return_value='t'):
        assert builtin_engine.build_config(cfg)['allow_delete'] is True
        cfg['File Management']['file_collection_management'] = 'Symlinked/Local'
        assert builtin_engine.build_config(cfg)['allow_delete'] is False
        assert builtin_engine.build_config({'Built-in Mount': {}})['allow_delete'] is False


def test_library_delete_takes_one_episode_of_a_pack(mount, tmp_path):
    folder, _, get = mount
    items = _nzb_items(1)
    items[0]['location_on_disk'] = '/data/tv/Show.S01/Show.S01E01.mkv'
    with mock.patch.object(dm, 'builtin_mount_file', return_value=str(folder / 'Show.S01E01.mkv')):
        res, *_ = _run_batch(_make_manager(using_symlinks=False), items, tmp_path)
    assert res['success'] is True
    assert sorted(p.name for p in folder.iterdir()) == ['Show.S01E02.mkv']


def test_restore_asks_the_engine_for_the_items_files(mount):
    _, cfg, get = mount
    client = mock.Mock()
    client._call.return_value = (200, {'restored': 1})
    with mock.patch('usenet.builtin_client.get_builtin_client', return_value=client):
        assert mount_debrid.restore_files('nzb:job1', ['a/b.mkv', None], get) == 1
        client._call.assert_called_once_with('POST', '/jobs/job1/restore', timeout=10, json={'files': ['b.mkv']})
        cfg['File Management']['file_collection_management'] = 'Symlinked/Local'
        assert mount_debrid.restore_files('nzb:job1', ['b.mkv'], get) == 0
        assert client._call.call_count == 1
