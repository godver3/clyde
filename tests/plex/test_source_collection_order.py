"""Sort "default" means the source's own order, also for titles that arrive later.

FrostyNight 2026-12-31: a list sorted newest to oldest gave a collection in another
order. Plex puts every added title at the end and Clyde never moved it into place.
"""
import re
from unittest import mock

import pytest

from database import plex_collections as pc


class Plex:
    """One collection: appends added items, moves them, and only shows that order in custom mode."""

    def __init__(self, items, mode=2):
        self.items, self.mode = list(items), mode

    def put(self, url, **_):
        if m := re.search(r'/items/(\w+)/move\?(?:after=(\w+)&)?', url):
            key, after = m.groups()
            self.items.remove(key)
            self.items.insert(self.items.index(after) + 1 if after else 0, key)
        elif m := re.search(r'collectionSort=(\d)', url):
            self.mode = int(m.group(1))
        return mock.Mock(status_code=200)


@pytest.fixture
def library(app_db):
    conn = app_db()
    for n in range(1, 5):
        conn.execute("INSERT INTO media_items (imdb_id, ms_item_id, content_source, type, state, title, version) "
                     "VALUES (?, ?, 'MDBList_1', 'movie', 'Collected', ?, 'Default')", (f'tt{n}', f'r{n}', f'Movie {n}'))
    conn.commit()
    conn.close()


def _sync(plex, order, sort_by='default'):
    source = {'id': 'MDBList_1', 'type': 'MDBList', 'media_type': 'All',
              'plex_collection': {'enabled': True, 'sort_by': sort_by}}
    pairs = [(imdb, None) for imdb in order]
    with mock.patch.multiple(
            pc, _get_plex_credentials=lambda: ('http://plex', 'tok'), _get_machine_id=lambda *a: 'm',
            _get_library_sections=lambda *a: {'1': {'type': 'movie', 'title': 'Movies'}},
            _get_ratingkey_for_section=lambda *a: 'c1', _save_ratingkey_for_section=mock.DEFAULT,
            _rename_collection=mock.DEFAULT, _update_source_state=mock.DEFAULT, _save_sync_state=mock.DEFAULT,
            _get_source_state=lambda *a: {}, _get_section_id_map=lambda *a: {f'tt{n}': f'p{n}' for n in range(1, 5)},
            _get_collection_items=lambda *a: list(plex.items),
            _add_items_to_collection=lambda u, t, m, rk, keys: plex.items.extend(keys),
            _remove_item_from_collection=lambda u, t, rk, key: plex.items.remove(key)), \
         mock.patch.object(pc.requests, 'put', side_effect=plex.put), \
         mock.patch.object(pc.requests, 'get', side_effect=RuntimeError('no network')), \
         mock.patch.object(pc.time, 'sleep'):
        pc.sync_collection_for_source(source['id'], source, order, pairs)


def test_a_new_title_goes_where_the_list_has_it(library):
    plex = Plex(['p2', 'p1'])
    _sync(plex, ['tt4', 'tt3', 'tt2', 'tt1'])
    assert plex.items == ['p4', 'p3', 'p2', 'p1']


def test_a_reordered_list_reorders_the_collection(library):
    plex = Plex(['p1', 'p2', 'p3', 'p4'])
    _sync(plex, ['tt3', 'tt1', 'tt4', 'tt2'])
    assert plex.items == ['p3', 'p1', 'p4', 'p2']


def test_back_to_list_order_after_sorting_by_title(library):
    plex = Plex(['p2', 'p1'])
    _sync(plex, ['tt1', 'tt2'], sort_by='title')
    assert plex.mode == 1
    _sync(plex, ['tt1', 'tt2'])
    assert (plex.mode, plex.items) == (2, ['p1', 'p2'])
