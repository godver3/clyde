"""Packs numbered differently from TVDB, for shows on the default order.

Buzz Lightyear's releases call TVDB's S01E47 "Sunquake" S01E46. Matched by number,
the pack filled E46 with Sunquake. The title decides in a pack.
"""
import json
import sqlite3

import pytest

import database  # noqa: F401  -- importing queues.media_matcher first is circular
from queues import media_matcher as mm
from scraper.functions import episode_order_mapping as eom

IMDB = 'tt0260602'
TITLES = {45: 'Conspiracy of Toys', 46: 'At Large on a Small Planet', 47: 'Sunquake', 48: 'First Missions'}
PACK = ['Buzz.S01E44.Conspiracy.of.Toys.480p.mkv', 'Buzz.S01E45.At.Large.on.a.Small.Planet.480p.mkv',
        'Buzz.S01E46.Sunquake.480p.mkv', 'Buzz.S01E47.First.Missions.480p.mkv']


@pytest.fixture(autouse=True)
def stored(monkeypatch, tmp_path):
    db = sqlite3.connect(tmp_path / 'cli_battery.db')
    db.executescript('CREATE TABLE items (id, imdb_id, title, type); CREATE TABLE seasons (id, item_id, season_number);'
                     'CREATE TABLE episodes (season_id, episode_number, title); CREATE TABLE metadata (item_id, key, value)')
    db.execute("INSERT INTO items VALUES (1, ?, 'Buzz Lightyear', 'show')", (IMDB,))
    db.execute('INSERT INTO seasons VALUES (1, 1, 1)')
    db.executemany('INSERT INTO episodes VALUES (1, ?, ?)', TITLES.items())
    db.execute("INSERT INTO metadata VALUES (1, 'aliases', ?)", (json.dumps(json.dumps({'us': ['Buzz']})),))
    db.commit()
    db.close()
    monkeypatch.setenv('USER_DB_CONTENT', str(tmp_path))
    monkeypatch.setattr(eom, 'order_mapping', lambda imdb: None)
    monkeypatch.setattr('utilities.settings.get_setting', lambda *a, **k: False)
    eom.clear_order_mapping_cache()
    yield
    eom.clear_order_mapping_cache()


def _item(episode):
    return {'id': episode, 'type': 'episode', 'title': 'Buzz', 'series_title': 'Buzz', 'imdb_id': IMDB,
            'season_number': 1, 'episode_number': episode, 'version': '1080p', 'genres': [], 'tmdb_id': '1'}


def _parsed(matcher, names):
    return [matcher._parse_file_info({'path': f'/Buzz.S01/{n}', 'bytes': 10 ** 9}) for n in names]


def test_pack_files_go_to_the_episode_they_are_titled_as():
    m = mm.MediaMatcher()
    files = _parsed(m, PACK)
    for episode, name in ((46, PACK[1]), (47, PACK[2])):
        assert m.find_best_match_from_parsed(files, _item(episode))[0] == name
    related = m.find_related_items(files, [], [_item(46), _item(47)], _item(45), torrent_title='Buzz S01 480p')
    assert {i['episode_number']: f for i, f in related} == {46: PACK[1], 47: PACK[2]}


def test_no_file_rather_than_the_wrong_one():
    m = mm.MediaMatcher()
    files = _parsed(m, [PACK[2], 'Buzz.S01E90.480p.mkv'])
    assert m.find_best_match_from_parsed(files, _item(46)) is None
    assert 46 in m.title_conflicts   # the adding queue doesn't retry the pack at once


def test_unaffected():
    m = mm.MediaMatcher()
    untitled = ['Buzz.S01E46.480p.mkv', 'Buzz.S01E47.480p.mkv']
    assert m.find_best_match_from_parsed(_parsed(m, untitled), _item(46))[0] == untitled[0]
    single = _parsed(m, [PACK[2]])   # a lone file was chosen by the search or by hand
    assert m.find_best_match_from_parsed(single, _item(46))[0] == PACK[2]
    assert not m.title_conflicts


def test_direct_mount_keeps_the_files_own_numbers(monkeypatch):
    monkeypatch.setattr('utilities.settings.get_setting',
                        lambda s, k=None, d=None: 'Plex' if k == 'file_collection_management' else False)
    m = mm.MediaMatcher()
    assert m.find_best_match_from_parsed(_parsed(m, PACK), _item(46))[0] == PACK[2]


def test_upgrade_hub_candidates():
    def scored(name):
        return (10.0, {'title': name, 'parsed_info': {'seasons': [1], 'episodes': [46]}})
    wrong, right, untitled = scored(PACK[2]), scored('Buzz.S01E46.At.Large.on.a.Small.Planet.1080p'), scored('Buzz.S01E46.1080p')
    assert eom.drop_other_episodes([wrong, right, untitled], IMDB, 1, 46) == [right, untitled]
    assert eom.drop_other_episodes([wrong], None, 1, 46) == [wrong]


@pytest.mark.parametrize('name, expected', [
    ('[Grp] Buzz - 46 - First Missions [1080p][AAC]', (1, 48)),
    ('[Grp] Buzz - 46v2 - Sunquake [1080p]', (1, 47)),
    ('[Grp] Buzz - 46 - At Large on a Small Planet [1080p]', None),
    ('[Grp] Buzz - 46 [1080p]', None),
    ('[Grp] Buzz - 01 - 46 [1080p]', None),
])
def test_titles_after_an_absolute_number(name, expected):
    assert eom.stored_episode_titles(IMDB).other_episode(name, (1, 46)) == expected
