"""ScrapingQueue.update() ordering.

A final global sort by (imdb_id, season, episode) used to override source priority,
Movies/Episodes First and the release-date sort across shows. Now each show is one
contiguous group, placed where its highest-ranked episode landed and ordered S/E
inside; movies and items without an imdb_id are groups of their own.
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


def test_interleaved_priorities_keep_each_show_contiguous():
    rows = [_row(1, 'tt1', season=1, episode=2, source='High'),
            _row(2, 'tt2', season=1, episode=1, source='Mid'),
            _row(3, 'tt1', season=1, episode=1, source='Low'),
            _row(4, 'tt2', season=1, episode=2, source='Low')]
    # source order is 1,2,3,4: tt1 first appears at 1, tt2 at 2
    assert _update(rows, content_source_priority='High,Mid,Low') == [3, 1, 2, 4]


def test_default_config_is_contiguous_per_show():
    rows = [_row(1, 'tt2', season=1, episode=2), _row(2, 'tt1', season=1, episode=2),
            _row(3, 'tt2', season=1, episode=1), _row(4, 'tt1', season=1, episode=1)]
    assert _update(rows) == [3, 1, 4, 2]


def test_movies_and_items_without_imdb_are_their_own_groups():
    rows = [_row(1, 'tt1', season=1, episode=2), _row(2, None, season=1, episode=1),
            _row(3, 'tt1', season=1, episode=1), _row(4, None, season=1, episode=2),
            _row(5, 'tt9', type_='movie')]
    assert _update(rows) == [3, 1, 2, 4, 5]


def test_force_priority_still_wins():
    rows = [_row(1, 'tt1', season=1, episode=1, source='High'),
            _row(2, 'tt2', season=1, episode=1, source='Low', force=1)]
    assert _update(rows, content_source_priority='High,Low')[0] == 2
