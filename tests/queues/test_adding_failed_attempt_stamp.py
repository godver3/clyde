"""Every Adding-queue failure path stamps the attempt's torrent the same way.

The 'No valid torrent info or magnet found' path set item['torrent_id'] bare: no
'nzb:' prefix for a cli_mount job (so its id was sent to the debrid provider for
removal) and no _torrent_reused flag (so a torrent that was already on the account
— maybe the user's own — was deleted when the item failed). All paths now go
through _stamp_failed_attempt_torrent.
"""
from unittest import mock

import pytest

import database  # noqa: F401  (app import order)
from queues import adding_queue
from queues.adding_queue import AddingQueue


def _queue(provider=None):
    q = AddingQueue.__new__(AddingQueue)
    q.items = []
    q._nzb_submitted_ids = set()
    q._adding_ticks = {}
    q._nzb_downloading_job_ids = set()
    q._held_summary = None
    q._held_summary_at = 0.0
    q.debrid_provider = provider
    return q


class TestStampFailedAttemptTorrent:
    def test_nzb_id_is_prefixed_and_reported(self):
        item = {}
        is_nzb = AddingQueue._stamp_failed_attempt_torrent(item, {'id': 'job9', '_is_nzb': True})
        assert is_nzb is True
        assert item['torrent_id'] == 'nzb:job9'
        assert item['_torrent_reused'] is False

    def test_already_prefixed_nzb_id_is_not_double_prefixed(self):
        item = {}
        AddingQueue._stamp_failed_attempt_torrent(item, {'id': 'nzb:job9', '_is_nzb': True})
        assert item['torrent_id'] == 'nzb:job9'

    def test_reused_torrent_is_marked(self):
        item = {}
        is_nzb = AddingQueue._stamp_failed_attempt_torrent(item, {'id': 'RD1', '_reused': True})
        assert is_nzb is False
        assert item['torrent_id'] == 'RD1'
        assert item['_torrent_reused'] is True

    @pytest.mark.parametrize('torrent_info', [None, {}, {'_is_nzb': True}])
    def test_no_torrent_id_stamps_nothing(self, torrent_info):
        item = {'torrent_id': 'KEEP'}
        assert AddingQueue._stamp_failed_attempt_torrent(item, torrent_info) is False
        assert item == {'torrent_id': 'KEEP'}


def _qm():
    qm = mock.Mock()
    qm.queues = {}
    qm.upgrade_process_locks = set()
    qm.generate_identifier.return_value = 'Some Movie (movie)'
    return qm


def _run_no_valid_info_path(q, item, torrent_info):
    """Drive process() to the 'No valid torrent info or magnet found' failure:
    the attempt returns torrent_info but no magnet, and nothing is parkable."""
    q.items = [item]
    q._process_results_with_mode = mock.Mock(return_value=(torrent_info, None, None))
    qm = _qm()
    with mock.patch.object(adding_queue, 'accepts_uncached_now', return_value=False), \
            mock.patch('utilities.acquisition_health.usable_results', side_effect=lambda results, providers: results), \
            mock.patch('debrid.get_grab_providers', return_value=[]), \
            mock.patch('database.get_media_item_by_id', return_value={'id': item['id'], 'state': 'Adding'}), \
            mock.patch.object(adding_queue, 'mark_current_grab'), \
            mock.patch.object(adding_queue, 'torrent_has_other_active_owner', return_value=False):
        q.process(qm)
    return qm


def _item(**kw):
    base = {'id': 1, 'type': 'movie', 'title': 'Some Movie',
            'scrape_results': [{'title': 'Some.Movie.1080p', 'magnet': 'magnet:?xt=urn:btih:abc'}]}
    base.update(kw)
    return base


@pytest.fixture(autouse=True)
def _no_single_fallback(app_settings):
    app_settings.setdefault('Scraping', {})['fallback_to_single_enabled'] = False


def test_no_valid_info_path_never_removes_a_reused_torrent():
    # Review finding: this path stamped neither _torrent_reused nor the nzb: prefix,
    # so the failure cleanup deleted a torrent that was already on the account.
    provider = mock.Mock()
    q = _queue(provider)
    item = _item()

    qm = _run_no_valid_info_path(q, item, {'id': 'RD_USERS_OWN', '_reused': True})

    assert item['torrent_id'] == 'RD_USERS_OWN'
    assert item['_torrent_reused'] is True
    provider.remove_torrent.assert_not_called()
    qm.move_to_sleeping.assert_called_once()


def test_no_valid_info_path_nzb_job_is_prefixed_and_not_sent_to_the_debrid_provider():
    provider = mock.Mock()
    q = _queue(provider)
    item = _item()

    qm = _run_no_valid_info_path(q, item, {'id': 'job9', '_is_nzb': True})

    assert item['torrent_id'] == 'nzb:job9'
    provider.remove_torrent.assert_not_called()
    qm.move_to_sleeping.assert_called_once()


def test_no_valid_info_path_fresh_torrent_is_still_removed():
    provider = mock.Mock()
    q = _queue(provider)
    item = _item()

    qm = _run_no_valid_info_path(q, item, {'id': 'RD_NEW'})

    assert item['torrent_id'] == 'RD_NEW'
    provider.remove_torrent.assert_called_once()
    assert provider.remove_torrent.call_args[0][0] == 'RD_NEW'
    qm.move_to_sleeping.assert_called_once()
