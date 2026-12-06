"""Fetched episode orders are stored in cli_battery and reused (episode_order.seasons_for_order)."""
import sqlite3
from datetime import timedelta
from unittest import mock

import pytest

from cli_battery.app import episode_order as eo

DVD = {1: {'episode_count': 2, 'episodes': {
    1: {'title': 'Pilot', 'tvdb_id': '11', 'tmdb_id': 21, 'absolute': 1, 'first_aired': '2020-01-01T00:00:00Z'},
    2: {'title': 'Second', 'tvdb_id': '12', 'tmdb_id': None, 'absolute': 2},
}}}


@pytest.fixture
def battery(tmp_path, monkeypatch):
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    from sqlalchemy import create_engine
    from cli_battery.app.database import Base
    engine = create_engine(f'sqlite:///{tmp_path / "cli_battery.db"}')
    Base.metadata.create_all(engine, tables=[Base.metadata.tables['episode_orderings']])
    engine.dispose()
    with mock.patch('cli_battery.app.tvdb_client.is_available', return_value=True):
        yield tmp_path / 'cli_battery.db'


def _rows(path):
    with sqlite3.connect(path) as conn:
        return conn.execute('SELECT imdb_id, ordering, season_number, episode_number, tvdb_id, tmdb_id '
                            'FROM episode_orderings ORDER BY episode_number').fetchall()


def test_default_order_is_stored_per_client():
    with mock.patch('cli_battery.app.tvdb_client.is_available', return_value=True):
        assert eo.ordering_key(None) == eo.ordering_key('default') == 'tvdb:default'
    with mock.patch('cli_battery.app.tvdb_client.is_available', return_value=False):
        assert eo.ordering_key('tvdb:official') == 'trakt:default'
    assert eo.ordering_key('tmdb_group:abc') == 'tmdb_group:abc'


def test_fetch_stores_the_order_with_ids(battery):
    with mock.patch.object(eo, '_fetch_seasons_for_order', return_value=DVD):
        assert eo.fetch_seasons_for_order('tt1', 'tvdb:dvd') == DVD
    assert _rows(battery) == [('tt1', 'tvdb:dvd', 1, 1, '11', '21'), ('tt1', 'tvdb:dvd', 1, 2, '12', None)]


def test_stored_copy_reads_back_like_a_fetch(battery):
    eo.save_ordering('tt1', 'tvdb:dvd', DVD)
    seasons, _ = eo.stored_ordering('tt1', 'tvdb:dvd')
    assert seasons[1]['episode_count'] == 2
    assert seasons[1]['episodes'][1]['title'] == 'Pilot'
    assert seasons[1]['episodes'][1]['tmdb_id'] == 21
    assert eo.stored_ordering('tt1', 'tvdb:absolute') is None
    assert eo.stored_ordering('tt2', 'tvdb:dvd') is None


def test_saving_again_replaces_the_order(battery):
    eo.save_ordering('tt1', 'tvdb:dvd', DVD)
    eo.save_ordering('tt1', 'tvdb:dvd', {1: {'episodes': {1: {'tvdb_id': '99'}}}})
    assert _rows(battery) == [('tt1', 'tvdb:dvd', 1, 1, '99', None)]


def test_fresh_stored_copy_is_used_without_fetching(battery):
    eo.save_ordering('tt1', 'tvdb:dvd', DVD)
    with mock.patch.object(eo, '_fetch_seasons_for_order') as fetch:
        assert eo.seasons_for_order('tt1', 'tvdb:dvd')[1]['episodes'][2]['title'] == 'Second'
    fetch.assert_not_called()


def test_old_stored_copy_is_fetched_again(battery):
    eo.save_ordering('tt1', 'tvdb:dvd', DVD)
    newer = {1: {'episodes': {1: {'title': 'Renamed', 'tvdb_id': '11'}}}}
    with mock.patch.object(eo, '_fetch_seasons_for_order', return_value=newer):
        assert eo.seasons_for_order('tt1', 'tvdb:dvd', max_age=timedelta(0)) == newer
    assert len(_rows(battery)) == 1


def test_old_stored_copy_is_used_when_the_fetch_fails(battery):
    eo.save_ordering('tt1', 'tvdb:dvd', DVD)
    with mock.patch.object(eo, '_fetch_seasons_for_order', side_effect=RuntimeError('TVDB down')):
        seasons = eo.seasons_for_order('tt1', 'tvdb:dvd', max_age=timedelta(0))
    assert seasons[1]['episodes'][1]['tvdb_id'] == '11'


def test_nothing_stored_and_fetch_fails(battery):
    with mock.patch.object(eo, '_fetch_seasons_for_order', return_value=None):
        assert eo.seasons_for_order('tt1', 'tvdb:dvd') is None


def test_no_table_yet_never_breaks_a_fetch(tmp_path, monkeypatch):
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    sqlite3.connect(tmp_path / 'cli_battery.db').close()
    with mock.patch('cli_battery.app.tvdb_client.is_available', return_value=True), \
            mock.patch.object(eo, '_fetch_seasons_for_order', return_value=DVD):
        assert eo.fetch_seasons_for_order('tt1', 'tvdb:dvd') == DVD
        assert eo.stored_ordering('tt1', 'tvdb:dvd') is None


GROUP = {1: {'episodes': {1: {'title': 'Rebirth', 'tmdb_id': '970179', 'source_season': 1, 'source_episode': 1},
                          2: {'title': 'Confrontation', 'tmdb_id': '998584', 'source_season': 1, 'source_episode': 2}}}}


def _group():
    return {s: {'episodes': {e: dict(ep) for e, ep in d['episodes'].items()}} for s, d in GROUP.items()}


def test_group_gets_tvdb_ids_once_and_keeps_them(battery):
    """Death Note's story-arc group carries only TMDB IDs and one-word titles:
    the scrape-time mapping joined nothing until the group had TVDB IDs."""
    order = 'tmdb_group:abc'
    tvdb = {('1', '1'): '311257', ('1', '2'): '311258'}

    def add_tvdb_ids(_show, seasons, positions):
        for s, e in positions:
            ep = seasons[s]['episodes'][e]
            ep['tvdb_id'] = tvdb[(str(ep['source_season']), str(ep['source_episode']))]
        return len(positions)

    seasons = _group()
    with mock.patch('cli_battery.app.direct_api.DirectAPI.get_show_metadata', return_value=({'ids': {'tmdb': 13916}}, 'battery')), \
            mock.patch('cli_battery.app.tmdb_episode_groups.add_tvdb_ids', side_effect=add_tvdb_ids) as lookup:
        assert eo.fill_group_tvdb_ids('tt1', order, seasons) == 2
        assert [r[4] for r in _rows(battery)] == ['311257', '311258']
        # The hourly refetch has no TVDB IDs again: the stored ones are kept, nothing is looked up
        eo.save_ordering('tt1', order, _group())
        assert [r[4] for r in _rows(battery)] == ['311257', '311258']
        assert eo.fill_group_tvdb_ids('tt1', order, eo.stored_ordering('tt1', order)[0]) == 0
    assert lookup.call_count == 1


def test_episode_tmdb_has_no_tvdb_id_for_is_not_asked_every_hour(battery):
    """A special TMDB has no TVDB ID for was looked up again on every hourly
    mapping rebuild; the answer "none" is now kept (30 days) like a found ID."""
    from cli_battery.app import tmdb_episode_groups as groups
    order = 'tmdb_group:abc'
    calls = []

    def fake_get(path):
        calls.append(path)
        return {'tvdb_id': 311257} if path.endswith('/episode/1/external_ids') else {'tvdb_id': None}

    with mock.patch('cli_battery.app.direct_api.DirectAPI.get_show_metadata', return_value=({'ids': {'tmdb': 13916}}, 'battery')), \
            mock.patch.object(groups, '_get', side_effect=fake_get):
        assert eo.fill_group_tvdb_ids('tt1', order, _group()) == 1
        assert len(calls) == 2
        # Hourly refetch (no IDs, no notes): the stored ID and the "none" note both come back
        refetched = _group()
        eo.save_ordering('tt1', order, refetched)
        assert refetched[1]['episodes'][1]['tvdb_id'] == '311257'
        assert groups.recently_checked(refetched[1]['episodes'][2])
        assert eo.fill_group_tvdb_ids('tt1', order, refetched) == 0
        assert eo.fill_group_tvdb_ids('tt1', order, eo.stored_ordering('tt1', order)[0]) == 0
    assert len(calls) == 2
    stale = {groups.NO_TVDB_ID_KEY: '2000-01-01'}
    assert not groups.recently_checked(stale)


def test_only_tmdb_groups_with_tvdb_aired_numbering_are_looked_up(battery):
    with mock.patch('cli_battery.app.tmdb_episode_groups.add_tvdb_ids') as lookup:
        assert eo.fill_group_tvdb_ids('tt1', 'tvdb:dvd', _group()) == 0
        with mock.patch('cli_battery.app.tvdb_client.is_available', return_value=False):
            assert eo.fill_group_tvdb_ids('tt1', 'tmdb_group:abc', _group()) == 0
    lookup.assert_not_called()


def test_group_mapping_joins_aired_numbering_once_it_has_tvdb_ids():
    from scraper.functions.episode_order_mapping import OrderMapping
    aired = {1: {'episodes': {1: {'title': 'Rebirth', 'tvdb_id': '311257'}, 2: {'title': 'Confrontation', 'tvdb_id': '311258'}}}}
    assert OrderMapping(_group(), aired).aired_to_order == {}
    group = _group()
    group[1]['episodes'][1]['tvdb_id'] = '311257'
    group[1]['episodes'][2]['tvdb_id'] = '311258'
    assert OrderMapping(group, aired).aired_to_order == {(1, 1): (1, 1), (1, 2): (1, 2)}


def test_a_fresh_fetch_comes_back_with_the_known_tvdb_ids(battery):
    order = 'tmdb_group:abc'
    with_ids = _group()
    with_ids[1]['episodes'][1]['tvdb_id'] = '311257'
    eo.save_ordering('tt1', order, with_ids)
    with mock.patch.object(eo, '_fetch_seasons_for_order', return_value=_group()):
        fetched = eo.fetch_seasons_for_order('tt1', order)
    assert fetched[1]['episodes'][1]['tvdb_id'] == '311257'
    assert 'tvdb_id' not in fetched[1]['episodes'][2]
