"""ScrapingQueue.update() ordering.

A final global sort by (imdb_id, season, episode) used to override source priority,
Movies/Episodes First and the release-date sort across shows. Episodes are now only
ordered S/E *within* their show, inside the slots the earlier sorts gave that show.
"""
from unittest import mock

import database
from queues import scraping_queue
from queues.scraping_queue import ScrapingQueue


def _row(id_, imdb, type_='episode', season=None, episode=None, source='A', force=0, release='2024-01-01'):
    return {'id': id_, 'imdb_id': imdb, 'type': type_, 'season_number': season, 'episode_number': episode,
            'content_source': source, 'force_priority': force, 'release_date': release}


def _update(rows, **settings):
    def fake_setting(section, key, default=None):
        return settings.get(key, default)

    q = ScrapingQueue()
    with mock.patch.object(database, 'get_all_media_items', return_value=rows), \
            mock.patch.object(scraping_queue, 'get_setting', side_effect=fake_setting):
        q.update()
    return [i['id'] for i in q.items]


def test_source_priority_not_overridden_across_shows():
    rows = [_row(1, 'tt1', season=1, episode=1, source='Low'),
            _row(2, 'tt2', season=1, episode=1, source='High')]
    # tt1 < tt2 alphabetically: the old global sort put the Low-priority show first
    assert _update(rows, content_source_priority='High,Low') == [2, 1]


def test_movies_first_not_overridden():
    rows = [_row(1, 'tt1', season=1, episode=1), _row(2, 'tt9', type_='movie')]
    assert _update(rows, queue_sort_order='Movies First') == [2, 1]
    assert _update(rows, queue_sort_order='Episodes First') == [1, 2]


def test_release_date_order_kept_across_shows():
    rows = [_row(1, 'tt1', season=1, episode=1, release='2020-01-01'),
            _row(2, 'tt2', season=1, episode=1, release='2024-06-01')]
    assert _update(rows, sort_by_release_date_desc=True) == [2, 1]


def test_episodes_ordered_within_show():
    rows = [_row(1, 'tt1', season=2, episode=1), _row(2, 'tt1', season=1, episode=3),
            _row(3, 'tt1', season=1, episode=2)]
    assert _update(rows) == [3, 2, 1]


def test_show_keeps_its_slots_when_interleaved_with_other_source():
    # show tt1 has episodes from a high and a low priority source around tt2's
    rows = [_row(1, 'tt1', season=1, episode=2, source='High'),
            _row(2, 'tt2', season=1, episode=1, source='Mid'),
            _row(3, 'tt1', season=1, episode=1, source='Low')]
    # slots by source: [1(High), 2(Mid), 3(Low)] -> tt1 owns slots 0 and 2, filled in S/E order
    assert _update(rows, content_source_priority='High,Mid,Low') == [3, 2, 1]


def test_force_priority_still_wins():
    rows = [_row(1, 'tt1', season=1, episode=1, source='High'),
            _row(2, 'tt2', season=1, episode=1, source='Low', force=1)]
    assert _update(rows, content_source_priority='High,Low')[0] == 2
