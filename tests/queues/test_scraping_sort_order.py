"""Scraping queue order: Queue Sort Order, Content Source Priority and the
release-date sort all apply (queues.scraping_queue.scraping_sort_key).

The queue used to finish with a sort keyed on (imdb_id, season, episode),
which re-sorted everything by IMDb ID: Movies First did nothing.
"""
import database  # noqa: F401  (app import order)
from queues.scraping_queue import scraping_sort_key


def _ep(imdb, s, e, **kw):
    return {'type': 'episode', 'imdb_id': imdb, 'season_number': s, 'episode_number': e, **kw}


def _mv(imdb, **kw):
    return {'type': 'movie', 'imdb_id': imdb, **kw}


ITEMS = [_ep('tt0001', 1, 2), _mv('tt0009'), _ep('tt0001', 1, 1), _mv('tt0002'), _ep('tt0005', 2, 1)]


def _order(items, *args):
    return [(i['imdb_id'], i.get('season_number'), i.get('episode_number')) for i in sorted(items, key=scraping_sort_key(*args))]


def test_movies_first():
    out = _order(ITEMS, 'Movies First', '', False)
    assert [x[0] for x in out[:2]] == ['tt0002', 'tt0009']
    assert out[2:] == [('tt0001', 1, 1), ('tt0001', 1, 2), ('tt0005', 2, 1)]


def test_episodes_first():
    out = _order(ITEMS, 'Episodes First', '', False)
    assert out[:3] == [('tt0001', 1, 1), ('tt0001', 1, 2), ('tt0005', 2, 1)]
    assert [x[0] for x in out[3:]] == ['tt0002', 'tt0009']


def test_source_priority_beats_type_and_forced_beats_all():
    items = [_mv('tt0002', content_source='A'), _ep('tt0001', 1, 1, content_source='B'),
             _mv('tt0003', content_source='C', force_priority=True)]
    out = _order(items, 'Movies First', 'B, A', False)
    assert [x[0] for x in out] == ['tt0003', 'tt0001', 'tt0002']


def test_release_date_newest_first_unknown_last():
    items = [_mv('tt0001', release_date='2020-01-01'), _mv('tt0002', release_date='Unknown'),
             _mv('tt0003', release_date='2026-11-30')]
    assert [x[0] for x in _order(items, 'None', '', True)] == ['tt0003', 'tt0001', 'tt0002']


def test_release_date_sort_keeps_a_shows_episodes_in_order():
    # A show is placed by its newest episode; its episodes still run E01 -> E03.
    items = [_ep('tt0001', 1, e, release_date=f'2026-01-0{e}') for e in (1, 2, 3)]
    items += [_mv('tt0009', release_date='2026-01-02'), _mv('tt0008', release_date='2026-02-01')]
    out = [(i['imdb_id'], i.get('episode_number')) for i in sorted(items, key=scraping_sort_key('None', '', True, items))]
    assert out == [('tt0008', None), ('tt0001', 1), ('tt0001', 2), ('tt0001', 3), ('tt0009', None)]
