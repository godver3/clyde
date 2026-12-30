"""A torrent left behind a failed NZB is tried next tick, not blacklisted.

An NZB attempt ends the item's tick (one attempt per item per tick) and drops
that NZB from scrape_results. When the results left were all torrents, the
Adding queue blacklisted the item instead of retrying, so they were never tried.
Seen 2026-12-05 on Dar-E-Nijaat S01E17/E19: two copies of a not-wanted NZB
ranked above a Comet debrid-account torrent; the torrent was never attempted.
"""
import os
import tempfile
from unittest import mock

for _var in ('USER_CONFIG', 'USER_DB_CONTENT', 'USER_LOGS'):
    os.environ.setdefault(_var, tempfile.mkdtemp())

import database  # noqa: F401,E402  (app import order)
import queues.adding_queue as aq  # noqa: E402
from queues.torrent_processor import NZB_ATTEMPT_MADE_KEY  # noqa: E402

NZB = {'title': 'Show.S01E19.2160p.WEB-DL-Telly', 'nzb_url': 'https://idx/getnzb/1.nzb', 'protocol': 'nzb'}
TORRENT = {'title': 'Show (2026) - S01E19 - Episode 19.mp4', 'source': 'Comet_1 - DebridAccount|debridlink',
           'magnet': 'magnet:?xt=urn:btih:59fa0089fc6bf3333c8c3d8000000000000000aa'}


def _queue(item):
    q = aq.AddingQueue.__new__(aq.AddingQueue)
    q.items = [item]
    q._adding_ticks = {}
    q._nzb_submitted_ids = set()
    q._nzb_downloading_job_ids = set()
    q._held_summary = None
    q._held_summary_at = 0.0
    q.torrent_processor = mock.Mock()
    q.media_matcher = mock.Mock()
    q.debrid_provider = mock.Mock()
    q.remove_item = mock.Mock()
    q._handle_failed_item = mock.Mock()
    q._stamp_failed_attempt_torrent = mock.Mock(return_value=False)
    return q


def _tick(q, process_results):
    qm = mock.Mock()
    qm.queues = {}
    qm.upgrade_process_locks = set()
    q.torrent_processor.process_results.side_effect = process_results

    def gs(section, key, default=None):
        if section == 'Queue' and key == 'item_process_delay_seconds':
            return 0.0
        return default

    with mock.patch.object(aq, 'get_setting', side_effect=gs), \
         mock.patch.object(aq, 'accepts_uncached_now', return_value=False), \
         mock.patch('database.get_media_item_by_id', side_effect=lambda _id: {'id': _id, 'state': 'Adding'}), \
         mock.patch('debrid.get_debrid_providers', return_value=[]), \
         mock.patch('utilities.acquisition_health.usable_results', side_effect=lambda rs, *a, **k: rs):
        q.process(qm)


def _nzb_fails(results, accept_uncached=False, item=None, adding_queue_items=None):
    """What _process_results_inner does for a rejected NZB: mark the attempt,
    drop that result, end the tick."""
    item[NZB_ATTEMPT_MADE_KEY] = True
    item['scrape_results'] = [r for r in item['scrape_results'] if r.get('nzb_url') != NZB['nzb_url']]
    return None, None, None


def _item(results):
    return {'id': 199505, 'title': 'Show', 'type': 'episode', 'state': 'Adding',
            'filled_by_torrent_id': None, 'scrape_results': [dict(r) for r in results]}


def test_torrent_left_after_the_last_nzb_is_retried():
    item = _item([NZB, TORRENT])
    q = _queue(item)
    _tick(q, _nzb_fails)
    q._handle_failed_item.assert_not_called()
    assert item in q.items
    assert [r['title'] for r in item['scrape_results']] == [TORRENT['title']]


def test_torrents_only_failure_still_fails_the_item():
    item = _item([TORRENT])
    q = _queue(item)
    _tick(q, lambda results, accept_uncached=False, item=None, adding_queue_items=None: (None, None, None))
    q._handle_failed_item.assert_called_once()


def test_last_nzb_failing_with_nothing_left_fails_the_item():
    item = _item([NZB])
    q = _queue(item)
    _tick(q, _nzb_fails)
    q._handle_failed_item.assert_called_once()
