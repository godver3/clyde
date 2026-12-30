"""is_on_debrid_mount: the one check every delete path uses before os.remove,
so a stale Plex.mounted_file_location doesn't let a delete unlink files on
a cli_mount / built-in engine mount (cli_mount drops the torrent once its
last file is unlinked)."""

import pytest

from utilities import deletion_manager as dm


@pytest.fixture
def no_settings(monkeypatch, tmp_path):
    mounts = tmp_path / 'mounts'
    mounts.write_text('')
    monkeypatch.setattr(dm, 'get_setting', lambda *a, **k: '' if len(a) > 1 else {})
    real_open = open

    def fake_open(path, *a, **k):
        return real_open(mounts if path == '/proc/mounts' else path, *a, **k)

    monkeypatch.setattr('builtins.open', fake_open)
    return mounts


def test_fuse_mount_counts_even_with_a_stale_setting(no_settings):
    no_settings.write_text(
        'decypharr /mnt/remote/realdebrid fuse.decypharr rw 0 0\n'
        'pool /mnt/pool fuse.mergerfs rw 0 0\n'
    )
    assert dm.is_on_debrid_mount('/mnt/remote/realdebrid/__all__/Show.S01/e1.mkv')
    # mergerfs pools are real disks: Local-mode downloads there are deleted
    assert not dm.is_on_debrid_mount('/mnt/pool/downloads/e1.mkv')


def test_configured_mount_location_and_root_slash(no_settings):
    assert dm.is_on_debrid_mount('/mnt/zurg/__all__/x.mkv', '/mnt/zurg')
    assert not dm.is_on_debrid_mount('/mnt/zurgish/x.mkv', '/mnt/zurg')
    assert not dm.is_on_debrid_mount('/anything.mkv', '/')
    assert not dm.is_on_debrid_mount('', '/mnt/zurg')


def test_manager_uses_the_same_roots(no_settings):
    no_settings.write_text('clid-engine /mnt/engine fuse.clid rw 0 0\n')
    manager = dm.DeletionManager.__new__(dm.DeletionManager)
    assert manager._on_debrid_mount('/mnt/engine/a.mkv', '')
    assert not manager._on_debrid_mount('/data/local/a.mkv', '')
