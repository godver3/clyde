"""The Upgrade Hub's index over the NZB feed history matches like a plain scan did."""
from unittest import mock

import database  # noqa: F401 - app import order
from database import nzb_upgrade
from scraper.newznab import _normalize_imdb


def _rel(title, year=None, imdb=''):
    return {'title': title, 'parsed_info': {'title': title, 'year': year, 'newznab_imdb': _normalize_imdb(imdb)}}


POOL = [
    _rel('The Office', 2005),
    _rel('Office The'),
    _rel('The Office', 2001),
    _rel('Completely Different', 2005, 'tt0386676'),
    _rel('The Office', 2005, 'tt9999999'),
    _rel('The Office', 'None'),
    _rel('Star Wars', 1977),
]


def _match(**kw):
    found = nzb_upgrade._filter_pool_for_item(nzb_upgrade.PoolIndex(POOL), 'The Office', 2005, **kw)
    return [POOL.index(r) for r in found]


def test_title_word_order_year_and_imdb_rules():
    assert _match() == [0, 1, 4, 5]
    assert _match(imdb_id='tt0386676', trust_imdb=False) == [0, 1, 3, 4, 5]
    assert _match(imdb_id='tt0386676') == [0, 1, 3, 5]


def test_a_shows_episodes_share_one_search():
    index = nzb_upgrade.PoolIndex(POOL)
    with mock.patch.object(index, '_find', wraps=index._find) as find:
        first = nzb_upgrade._filter_pool_for_item(index, 'The Office', 2005)
        first.clear()  # a caller changing its list must not change the kept answer
        assert len(nzb_upgrade._filter_pool_for_item(index, 'The Office', 2005)) == 4
    assert find.call_count == 1
