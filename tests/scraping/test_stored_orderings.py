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
