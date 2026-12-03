"""Which episode orders the request and show pickers offer."""
from unittest import mock

import pytest

from cli_battery.app import episode_order as eo

ORDERS = [{'id': i, 'name': i} for i in ('default', 'tvdb:dvd', 'tvdb:absolute', 'tmdb_group:arcs')]


def _seasons(count, future=0):
    eps = {n: {'first_aired': '2010-01-01T00:00:00Z'} for n in range(1, count + 1)}
    eps.update({count + n: {'first_aired': '2999-01-01'} for n in range(1, future + 1)})
    return {0: {'episodes': {1: {}}}, 1: {'episodes': eps}}


@pytest.fixture(autouse=True)
def _clear():
    eo._counts.clear()
    yield
    eo._counts.clear()


def _offer(seasons, current=None):
    with mock.patch.object(eo, 'fetch_seasons_for_order', side_effect=lambda imdb, order: seasons.get(order)):
        return [(o['id'], o['advanced']) for o in eo.orders_to_offer('tt1', ORDERS, current)]


def test_common_first_and_incomplete_left_out():
    seasons = {'default': _seasons(50, future=3), 'tvdb:dvd': _seasons(26), 'tvdb:absolute': _seasons(50),
               'tmdb_group:arcs': _seasons(50)}
    assert _offer(seasons) == [('default', False), ('tvdb:absolute', False), ('tmdb_group:arcs', True)]
    # The show's own order stays listed
    assert ('tvdb:dvd', True) in _offer(seasons, current='tvdb:dvd')


def test_uncountable_orders_stay():
    assert len(_offer({'default': _seasons(50)})) == 4
    eo._counts.clear()
    assert len(_offer({'tvdb:dvd': _seasons(1)})) == 4


def test_orders_that_merge_a_few_episodes_stay():
    # The Office's DVD order has 186 of 195 (two-parters merged)
    seasons = {'default': _seasons(195), 'tvdb:dvd': _seasons(186), 'tvdb:absolute': _seasons(195), 'tmdb_group:arcs': _seasons(170)}
    assert _offer(seasons) == [('default', False), ('tvdb:absolute', False), ('tvdb:dvd', True)]
