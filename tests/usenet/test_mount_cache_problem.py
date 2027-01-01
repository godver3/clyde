"""A cli_mount cache disk that can't be written to must not get releases marked broken.

bugas 2027-01-01: the cache drive turned read-only at 09:04. Every download after that
failed or failed its playability check, and about 60 good releases were blacklisted.
"""
import json
import time
from unittest import mock

import pytest

import database  # noqa: F401  (app import order)
from tests.usenet.test_nzb_stall_not_dead_marking import _runner
from queues.run_program import ProgramRunner
from usenet import mount_cache_problem as mcp
from usenet.climount_client import CliMountClient

READER = ('2027-01-01 13:24:59 | ERROR | [usenet] Failed to create streaming reader error="create cache: create temp '
          'subdir: mkdir /cache/streams/cache-16143: read-only file system" component=7z_parser')
REMOVE = ('2027-01-01 13:24:10 | WARN  | [dfs] failed to remove cache data file error="remove '
          '/cache/dfs/A.Movie/A.Movie.mkv: read-only file system" path="/cache/dfs/A.Movie/A.Movie.mkv"')


class Mount(CliMountClient):
    def __init__(self):
        self.enabled, self.base_url = True, 'http://mount'
        self.lines, self.asked, self.removed, self.down = [], 0, [], False

    def fetch_logs(self, lines=1000, level='all'):
        self.asked += 1
        if self.down:
            raise OSError('unreachable')
        want = [ln for ln in self.lines if level == 'all' or f'| {level.upper()}' in ln]
        return {'lines': want[-lines:], 'total': len(want)}

    def remove_nzb(self, job_id, entry_name=''):
        self.removed.append(job_id)
        return True

    def get_job_status(self, job_id):
        return {'state': 'failed', 'progress': 0, 'raw': {'state': 'error', 'info_hash': job_id}}


@pytest.fixture
def mount(monkeypatch):
    m = Mount()
    # type(client) is CliMountClient in production; the stand-in has to pass for it
    monkeypatch.setattr('usenet.climount_client.CliMountClient', Mount)
    monkeypatch.setattr('usenet.get_usenet_client', lambda: m)
    mcp.reset()
    m.now = time.monotonic()
    monkeypatch.setattr(mcp.time, 'monotonic', lambda: m.now)
    yield m
    mcp.reset()


@pytest.mark.parametrize('line, expected', [
    (READER, "cli_mount's cache disk is read-only (/cache)"),
    (REMOVE, "cli_mount's cache disk is read-only (/cache)"),
    (READER.replace('read-only file system', 'no space left on device'), "cli_mount's cache disk is full (/cache)"),
    (READER.replace('read-only file system', 'permission denied'),
     "cli_mount isn't allowed to write to its cache folder (/cache)"),
    (READER.replace('read-only file system', 'input/output error'),
     "cli_mount's cache disk has read/write errors (/cache)"),
    (REMOVE.replace('read-only file system', 'permission denied'), None),
    ('2027-01-01 13:24:59 | ERROR | [usenet] article not found on any provider', None),
    ('2027-01-01 13:24:59 | ERROR | [log] open /app/logs/x.log: read-only file system', None),
])
def test_reads_the_problem_from_the_log(mount, line, expected):
    mount.lines = [line]
    assert mcp.check() == expected
    assert mcp.current() == expected


def test_resumes_after_ten_quiet_minutes_and_pauses_again_on_a_new_failure(mount):
    mount.lines = [READER]
    assert mcp.check()
    mount.now += 9 * 60
    assert mcp.check()
    mount.now += 61
    assert mcp.check() is None
    mount.now += 3600
    assert mcp.check() is None  # the same old line never pauses twice
    mount.lines.append(READER.replace('13:24:59', '15:00:00'))
    mount.now += 61
    assert mcp.check()


def test_an_old_line_does_not_pause_after_a_restart(mount):
    mount.lines = [READER, '2027-01-01 14:00:00 | INFO  | all fine']
    assert mcp.check() is None


def test_an_unreachable_mount_changes_nothing(mount):
    mount.down = True
    assert mcp.check() is None
    mount.down, mount.lines = False, [READER]
    mount.now += 61
    assert mcp.check()
    mount.down = True
    mount.now += 61
    assert mcp.check()


def test_a_burst_of_failures_reads_the_log_once(mount):
    for _ in range(20):
        mcp.check()
    assert mount.asked == 2


def test_other_mounts_are_never_blamed(monkeypatch, mount):
    monkeypatch.setattr('usenet.get_usenet_client', mock.Mock)
    mount.lines = [READER]
    assert mcp.check() is None


def test_usenet_is_unavailable_while_paused(mount):
    from utilities import acquisition_health
    nzb, torrent = {'nzb_url': 'http://x'}, {'magnet': 'magnet:?'}
    mount.lines = [READER]
    mcp.check()
    with mock.patch.object(acquisition_health, 'provider_available', return_value=True):
        assert acquisition_health.usable_results([nzb, torrent], [object()]) == [torrent]


def _tick(runner):
    runner._nzb_health_last_duration = 0.0
    for counts in (ProgramRunner._nzb_folder_wait_counts, ProgramRunner._nzb_job_started_at,
                   ProgramRunner._nzb_ghost_repeat_counts):
        counts.clear()
    with mock.patch('utilities.settings.get_setting', side_effect=lambda s, k=None, d=None: d), \
         mock.patch('utilities.nzb_failure_cleanup.blacklist_and_cleanup_nzb_failure') as blacklist, \
         mock.patch('database.database_writing.update_media_item') as update, \
         mock.patch('usenet.repair_engine._client', lambda: __import__('usenet').get_usenet_client()), \
         mock.patch('database.get_db_connection') as db:
        db.return_value.execute.return_value.fetchone.return_value = (0,)
        runner.task_nzb_health_check()
    return blacklist, update


def test_failed_job_keeps_its_release_and_waits(mount):
    runner, adding, item = _runner()
    mount.lines = [READER]
    blacklist, update = _tick(runner)
    blacklist.assert_not_called()
    runner.queue_manager.move_to_wanted.assert_not_called()
    assert mount.removed == ['job0']
    assert item['filled_by_torrent_id'] is None
    saved = json.loads(update.call_args.kwargs['scrape_results'])
    assert [r['nzb_url'] for r in saved] == ['http://idx/nzb/AAA', 'http://idx/nzb/BBB']


def test_hand_picked_job_is_kept_to_try_again(mount):
    runner, adding, item = _runner()
    item.update(scrape_results=None, original_scraped_torrent_title='Movie (2026) - 1080p - (Movie.2026.1080p-GRP)')
    mount.lines = [READER]
    _, update = _tick(runner)
    assert json.loads(update.call_args.kwargs['scrape_results']) == [{
        'title': 'Movie.2026.1080p-GRP', 'original_title': 'Movie.2026.1080p-GRP',
        'nzb_url': 'http://idx/nzb/AAA', 'protocol': 'nzb'}]


def test_uploaded_nzb_goes_back_to_wanted_unmarked(mount):
    runner, adding, item = _runner()
    item.update(scrape_results=None, filled_by_magnet=None)
    mount.lines = [READER]
    blacklist, _ = _tick(runner)
    blacklist.assert_not_called()
    runner.queue_manager.move_to_wanted.assert_called_once()


def test_failed_job_is_still_marked_when_the_cache_is_fine(mount):
    runner, adding, item = _runner()
    blacklist, _ = _tick(runner)
    blacklist.assert_called_once()


def test_failed_playability_check_is_held_until_the_disk_works(mount):
    mount.lines = [READER]
    assert mcp.hold_failed_check('nzb:a')
    assert mcp.is_held('nzb:a') and not mcp.is_held('nzb:b')
    mount.now += 11 * 60
    mcp.check()
    assert not mcp.is_held('nzb:a')
    assert not mcp.hold_failed_check('nzb:a')


@pytest.mark.parametrize('engine', ['repair_engine', 'debrid_repair_engine'])
def test_nothing_is_repaired_meanwhile(mount, engine):
    import importlib
    mount.lines = [READER]
    assert importlib.import_module(f'usenet.{engine}').run_repair() == {'skipped': 'cache_problem'}


def test_a_submission_that_fails_at_once_is_kept(mount):
    from queues import torrent_processor as tp
    mount.lines = [READER]
    mcp.check()
    processor = tp.TorrentProcessor.__new__(tp.TorrentProcessor)
    with mock.patch('usenet.reset_usenet_client'):
        got = processor._process_nzb_result({'nzb_url': 'http://idx/nzb/A', 'title': 'A'}, {'id': 1, 'title': 'A'})
    assert got is tp.NZB_DEFERRED_INDEXER_COOLDOWN
