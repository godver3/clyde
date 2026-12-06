"""finish_collected: the one sequence after an item becomes Collected outside
update_media_item_state (Plex/Silo checks, queue reconcile)."""
from unittest import mock

import pytest

import database  # noqa: F401  (app import order)
import utilities.post_processing as pp


@pytest.fixture
def run(monkeypatch):
    calls = {'hooks': [], 'notes': [], 'upgrade_log': [], 'torrent': [], 'nzb': [], 'server': []}

    def go(item, cleanup=True, still_used=False):
        settings = {('Scraping', 'enable_upgrading_cleanup'): cleanup}
        monkeypatch.setattr(pp, 'get_setting', lambda s, k, default=None: settings.get((s, k), default))
        monkeypatch.setattr(pp, 'handle_state_change', lambda i: calls['hooks'].append(i['id']))
        monkeypatch.setattr('database.get_media_item_by_id', lambda i: item if item and item['id'] == i else None)
        monkeypatch.setattr('database.database_writing.add_to_collected_notifications', lambda n: calls['notes'].append(n))
        monkeypatch.setattr('queues.upgrading_queue.log_successful_upgrade', lambda n: calls['upgrade_log'].append(n['id']))
        provider = mock.Mock()
        provider.remove_torrent.side_effect = lambda tid, removal_reason='': calls['torrent'].append(tid)
        monkeypatch.setattr('debrid.provider_holding_torrent', lambda tid: provider)
        monkeypatch.setattr('database.collected_items._old_release_still_used', lambda rid: still_used)
        usenet = mock.Mock()
        usenet.remove_nzb.side_effect = lambda guid, entry_name='': calls['nzb'].append(guid)
        monkeypatch.setattr('usenet.get_usenet_client', lambda: usenet)
        monkeypatch.setattr('utilities.plex_functions.remove_file_from_plex', lambda t, p: calls['server'].append(p))
        result = pp.finish_collected(item['id'] if item else 5, 'Test')
        return result, calls
    return go


def test_new_item_runs_hooks_and_is_announced_as_collected(run):
    result, calls = run({'id': 1, 'title': 'Movie', 'state': 'Collected'})
    assert result['id'] == 1
    assert calls['hooks'] == [1]
    assert [(n['is_upgrade'], n['new_state']) for n in calls['notes']] == [(False, 'Collected')]
    assert calls['upgrade_log'] == calls['torrent'] == calls['server'] == []


def test_upgrade_is_announced_logged_and_replaced_release_removed(run):
    _, calls = run({'id': 2, 'title': 'Movie', 'upgrading_from': '/mnt/old/Movie.720p.mkv',
                    'upgrading_from_torrent_id': 'OLD', 'filled_by_torrent_id': 'NEW'})
    assert calls['notes'][0]['is_upgrade'] is True
    assert calls['upgrade_log'] == [2]
    assert calls['torrent'] == ['OLD']
    assert calls['server'] == ['/mnt/old/Movie.720p.mkv']


def test_upgrade_from_an_nzb_removes_it_from_cli_mount(run):
    _, calls = run({'id': 3, 'title': 'Show', 'upgrading_from': '/mnt/old.mkv',
                    'upgrading_from_torrent_id': 'nzb:abc', 'filled_by_torrent_id': 'NEW'})
    assert calls['nzb'] == ['abc'] and calls['torrent'] == []


def test_reused_release_is_never_removed(run):
    _, calls = run({'id': 4, 'title': 'Show', 'upgrading_from': '/mnt/old.mkv',
                    'upgrading_from_torrent_id': 'SAME', 'filled_by_torrent_id': 'SAME'})
    assert calls['torrent'] == []


def test_upgrade_cleanup_off_keeps_both_files(run):
    _, calls = run({'id': 6, 'title': 'Movie', 'upgrading_from': '/mnt/old.mkv',
                    'upgrading_from_torrent_id': 'OLD', 'filled_by_torrent_id': 'NEW'}, cleanup=False)
    assert calls['upgrade_log'] == [6]
    assert calls['torrent'] == calls['server'] == []


def test_item_gone_does_nothing(run):
    result, calls = run(None)
    assert result is None and calls['hooks'] == [] and calls['notes'] == []


@pytest.mark.parametrize('old_id', ['OLDPACK', 'nzb:pack'])
def test_replaced_pack_other_episodes_still_play_is_kept(run, old_id):
    _, calls = run({'id': 7, 'title': 'Show', 'upgrading_from': '/mnt/pack/S01E02.mkv',
                    'upgrading_from_torrent_id': old_id, 'filled_by_torrent_id': 'NEW'}, still_used=True)
    assert calls['torrent'] == calls['nzb'] == []
    assert calls['server'] == ['/mnt/pack/S01E02.mkv']   # only the upgraded episode's old file
    assert calls['upgrade_log'] == [7]
