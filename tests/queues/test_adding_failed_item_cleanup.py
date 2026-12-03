"""AddingQueue._handle_failed_item: don't regress Checking items; remove orphaned torrents.

An exception after move_to_checking (e.g. in record_grab) used to push an item that was
already in Checking back to Scraping/Sleeping/Blacklisted, and a torrent added for a
failed item stayed on the debrid account. Sibling blacklisting scanned every episode row.
"""
from unittest import mock

import pytest

import database  # noqa: F401  (app import order)
from debrid.base import ProviderUnavailableError
from queues import adding_queue
from queues.adding_queue import AddingQueue


def _queue(provider=None):
    q = AddingQueue.__new__(AddingQueue)
    q.items = []
    q._nzb_submitted_ids = set()
    q._adding_ticks = {}
    q.debrid_provider = provider
    q.media_matcher = mock.Mock(title_conflicts=set())
    return q


def _qm():
    qm = mock.Mock()
    qm.generate_identifier.return_value = 'Show S01E01'
    return qm


def _item(**kw):
    base = {'id': 1, 'type': 'episode', 'title': 'Show', 'torrent_id': 'RD1'}
    base.update(kw)
    return base


@pytest.fixture(autouse=True)
def _patches(app_settings):
    app_settings.setdefault('Scraping', {})['fallback_to_single_enabled'] = False
    with mock.patch.object(adding_queue, 'mark_current_grab') as mark, \
            mock.patch.object(adding_queue, 'torrent_has_other_active_owner', return_value=False), \
            mock.patch.object(adding_queue, 'unpark_item'):
        _patches.mark = mark
        yield


def _db_state(state, **extra):
    return mock.patch('database.get_media_item_by_id', return_value={'id': 1, 'state': state, **extra})


@pytest.mark.parametrize('state', ['Checking', 'Collected'])
def test_item_already_in_checking_is_left_alone(state):
    provider = mock.Mock()
    q = _queue(provider)
    qm = _qm()
    item = _item()
    q.items = [item]

    with _db_state(state):
        q._handle_failed_item(item, 'boom after move_to_checking', qm)

    for name in ('move_to_scraping', 'move_to_sleeping', 'move_to_blacklisted', 'move_to_wanted'):
        getattr(qm, name).assert_not_called()
    provider.remove_torrent.assert_not_called()
    _patches.mark.assert_not_called()
    assert q.items == []


def test_sleeping_path_removes_only_this_attempts_torrent():
    provider = mock.Mock()
    q = _queue(provider)
    qm = _qm()
    item = _item(torrent_id='RD_NEW', filled_by_torrent_id='RD_STALE')

    with _db_state('Adding'):
        q._handle_failed_item(item, 'boom', qm)

    provider.remove_torrent.assert_called_once()
    assert provider.remove_torrent.call_args[0][0] == 'RD_NEW'
    qm.move_to_sleeping.assert_called_once()
    _patches.mark.assert_called_once()


def test_stale_filled_by_torrent_is_never_removed():
    provider = mock.Mock()
    q = _queue(provider)
    qm = _qm()
    item = _item(torrent_id=None, filled_by_torrent_id='RD_STALE')

    with _db_state('Adding'):
        q._handle_failed_item(item, 'boom', qm)

    provider.remove_torrent.assert_not_called()
    qm.move_to_sleeping.assert_called_once()


def test_removal_failure_is_logged_not_raised():
    provider = mock.Mock()
    provider.remove_torrent.side_effect = ProviderUnavailableError('down')
    q = _queue(provider)
    qm = _qm()

    with _db_state('Adding'):
        q._handle_failed_item(_item(), 'boom', qm)

    qm.move_to_sleeping.assert_called_once()


def test_torrent_shared_with_other_active_item_is_kept():
    provider = mock.Mock()
    q = _queue(provider)
    qm = _qm()

    with _db_state('Adding'), mock.patch.object(adding_queue, 'torrent_has_other_active_owner', return_value=True):
        q._handle_failed_item(_item(), 'boom', qm)

    provider.remove_torrent.assert_not_called()


def test_nzb_job_is_not_removed_through_debrid_provider():
    provider = mock.Mock()
    q = _queue(provider)
    qm = _qm()

    with _db_state('Adding'):
        q._handle_failed_item(_item(torrent_id='nzb:job1'), 'boom', qm, is_nzb=True)

    provider.remove_torrent.assert_not_called()


def test_blacklist_uses_indexed_torrent_lookup_for_siblings():
    provider = mock.Mock()
    q = _queue(provider)
    qm = _qm()
    item = _item(release_date='2000-01-01', torrent_id='RD1')
    siblings = [
        {'id': 1, 'type': 'episode', 'state': 'Adding'},       # the failing item itself
        {'id': 2, 'type': 'episode', 'state': 'Wanted', 'title': 'S'},
        {'id': 3, 'type': 'episode', 'state': 'Collected'},
        {'id': 4, 'type': 'episode', 'state': 'Blacklisted'},
        {'id': 5, 'type': 'movie', 'state': 'Wanted'},
    ]

    with _db_state('Adding'), \
            mock.patch('database.get_media_items_by_torrent_id', return_value=siblings) as lookup, \
            mock.patch('database.stream_all_media_items', side_effect=AssertionError('full scan')):
        q._handle_failed_item(item, 'boom', qm)

    lookup.assert_called_once_with('RD1')
    moved = [c[0][0]['id'] for c in qm.move_to_blacklisted.call_args_list]
    assert moved == [1, 2]  # the item itself, then the one live sibling
    provider.remove_torrent.assert_called_once()


def test_reused_torrent_already_on_the_account_is_never_removed():
    # Review finding: a torrent the processor reused (already on the account, maybe
    # the user's own, tagged _reused) was deleted when a later step failed.
    provider = mock.Mock()
    q = _queue(provider)
    qm = _qm()
    item = _item(torrent_id='RD_USERS_OWN', _torrent_reused=True)

    with _db_state('Adding'):
        q._handle_failed_item(item, 'boom', qm)

    provider.remove_torrent.assert_not_called()
    qm.move_to_sleeping.assert_called_once()


def test_blacklist_removes_the_torrent_after_blacklisting_its_siblings():
    # The owner check kept the torrent while siblings were still in Adding/Checking;
    # removal now runs after they are blacklisted.
    provider = mock.Mock()
    q = _queue(provider)
    qm = _qm()
    order = []
    qm.move_to_blacklisted.side_effect = lambda it, src: order.append(('blacklist', it['id']))
    provider.remove_torrent.side_effect = lambda tid, **kw: order.append(('remove', tid))
    item = _item(release_date='2000-01-01', torrent_id='RD1')
    siblings = [{'id': 2, 'type': 'episode', 'state': 'Checking', 'title': 'S'}]

    with _db_state('Adding'), mock.patch('database.get_media_items_by_torrent_id', return_value=siblings):
        q._handle_failed_item(item, 'boom', qm)

    assert order == [('blacklist', 1), ('blacklist', 2), ('remove', 'RD1')]


@pytest.mark.parametrize('custom_order, shared, is_nzb, goes_to', [
    (True, True, False, 'move_to_sleeping'),    # pack kept for a sibling: it would be picked again
    (True, False, True, 'move_to_sleeping'),    # NZB jobs aren't marked not-wanted
    (True, False, False, 'move_to_wanted'),     # torrent removed and marked not-wanted
    (False, True, False, 'move_to_wanted'),     # default order: unchanged
    (False, False, True, 'move_to_wanted'),
])
def test_no_matching_file(custom_order, shared, is_nzb, goes_to):
    q, qm = _queue(mock.Mock()), _qm()
    with _db_state('Adding'), \
            mock.patch.object(q, '_torrent_has_other_active_owner', return_value=shared), \
            mock.patch.object(q, 'remove_unwanted_torrent'), \
            mock.patch('scraper.functions.episode_order_mapping.order_mapping',
                       return_value=object() if custom_order else None):
        q._handle_failed_item(_item(imdb_id='tt1'), 'No matching files found in torrent (parsed)', qm, is_nzb=is_nzb)
    for name in ('move_to_sleeping', 'move_to_wanted'):
        assert getattr(qm, name).called == (name == goes_to)


@pytest.mark.parametrize('shared, goes_to', [(True, 'move_to_sleeping'), (False, 'move_to_wanted')])
def test_pack_file_titled_as_another_episode(shared, goes_to):
    q, qm = _queue(mock.Mock()), _qm()
    item = _item(imdb_id='tt1')
    q.media_matcher.title_conflicts = {item['id']}
    with _db_state('Adding'), \
            mock.patch.object(q, '_torrent_has_other_active_owner', return_value=shared), \
            mock.patch.object(q, 'remove_unwanted_torrent'), \
            mock.patch('scraper.functions.episode_order_mapping.order_mapping', return_value=None):
        q._handle_failed_item(item, 'No matching files found in torrent (parsed)', qm)
    for name in ('move_to_sleeping', 'move_to_wanted'):
        assert getattr(qm, name).called == (name == goes_to)
