"""Manage Duplicate Versions -> Keep best quality.

It chose by the score stored when each file was picked but showed a different, freshly
calculated one, so it proposed deleting a 2160p shown at 161 and keeping a 1080p at 111.
"""
import sqlite3
from unittest import mock

from flask import Flask

from utilities.duplicate_ranking import rank_best_first

UHD = ("Heart of the Beast (2026) - {imdb-tt7526136} - Default - "
       "(MULTI.VF2.2160p.MA.WEB-DL.DV.HDR10_.DDP.Atmos.5.1.H.265-HY).mkv")
FHD = ("Heart of the Beast (2026) - {imdb-tt7526136} - Default - "
       "(WEBRip.1080p.DV.HDR10+.DDP.Atmos.5.1.x265-WiNHD).mkv")
VERSIONS = {'Default': {'max_resolution': '2160p', 'enable_hdr': True}}


def _item(id, file, score=0, **extra):
    return {'id': id, 'title': 'Heart of the Beast', 'type': 'movie', 'version': 'Default',
            'filled_by_file': file, 'current_score': score, **extra}


def _order(items, versions=VERSIONS, language='en'):
    return [i['id'] for i in rank_best_first(items, versions, language)]


def test_stored_scores_do_not_beat_better_quality():
    assert _order([_item(1, FHD, 900), _item(2, UHD, 400)]) == [2, 1]


def test_preferred_filters_count():
    versions = {'Default': {'max_resolution': '2160p', 'preferred_filter_out': [['MULTI', 5000]]}}
    assert _order([_item(1, FHD), _item(2, UHD)], versions) == [1, 2]


def test_equal_quality_uses_the_stored_score_then_the_newest():
    assert _order([_item(1, FHD, 900), _item(2, FHD, 400)]) == [1, 2]
    assert _order([_item(1, FHD), _item(2, FHD, None)]) == [2, 1]


def test_versions_with_different_weights_share_one_scale():
    versions = {'HD': {'max_resolution': '1080p', 'resolution_weight': 10},
                'UHD': {'max_resolution': '2160p', 'resolution_weight': 1}}
    assert _order([_item(1, FHD, version='HD'), _item(2, UHD, version='UHD*')], versions) == [2, 1]


def test_season_pack_name_does_not_count_against_an_episode():
    episode = {'type': 'episode', 'season_number': 1, 'episode_number': 2}
    pack = _item(1, 'S01E02.mkv', original_scraped_torrent_title='Show.S01.2160p.WEB-DL.x265-GRP', **episode)
    single = _item(2, 'Show.S01E02.1080p.WEB-DL.x264-GRP.mkv', **episode)
    assert _order([pack, single]) == [1, 2]


def test_file_without_quality_in_its_name_uses_the_stored_resolution():
    assert _order([_item(1, FHD), _item(2, 'movie.mkv', resolution='2160p')], language=None) == [2, 1]


def test_route_keeps_the_file_with_the_highest_shown_score():
    from routes.debug_routes import upgrade_cleanup
    columns = ('id', 'title', 'type', 'state', 'ghostlisted', 'content_source', 'version', 'imdb_id', 'tmdb_id',
               'season_number', 'episode_number', 'filled_by_file', 'location_basename', 'location_on_disk',
               'filled_by_torrent_id', 'current_score', 'resolution', 'original_scraped_torrent_title')
    view = upgrade_cleanup.cleanup_failed_upgrades
    while hasattr(view, '__wrapped__'):
        view = view.__wrapped__

    def setting(section, key=None, default=None):
        return {'versions': VERSIONS, 'preferred_language': 'en'}.get(key, default)

    for version_match in ('same', 'all'):
        for media_type, row_type in (('movie', 'movie'), ('show', 'episode')):
            conn = sqlite3.connect(':memory:')
            conn.row_factory = sqlite3.Row
            conn.execute(f"CREATE TABLE media_items ({', '.join(columns)})")
            for id, file, score in ((114075, FHD, 900.0), (126402, UHD, 400.0)):
                row = {'id': id, 'title': 'Heart of the Beast', 'type': row_type, 'state': 'Collected',
                       'ghostlisted': 0, 'version': 'Default', 'imdb_id': 'tt7526136', 'tmdb_id': '1',
                       'season_number': 1, 'episode_number': 1, 'filled_by_file': file, 'current_score': score}
                conn.execute(f"INSERT INTO media_items VALUES ({', '.join('?' * len(columns))})",
                             [row.get(c) for c in columns])
            form = {'dry_run': 'on', 'keep_action': 'keep_best_quality', 'version_match': version_match,
                    'media_type': media_type}
            with Flask(__name__).test_request_context(method='POST', data=form), \
                    mock.patch('database.core.get_db_connection', return_value=conn), \
                    mock.patch.object(upgrade_cleanup, 'get_setting', side_effect=setting):
                response = view()
            data = (response[0] if isinstance(response, tuple) else response).get_json()
            assert len(data['groups']) == 1, data
            keep, delete = data['groups'][0]['keep_items'], data['groups'][0]['delete_items']
            assert [i['id'] for i in keep] == [126402]
            assert [i['id'] for i in delete] == [114075]
            assert keep[0]['current_score'] > delete[0]['current_score']
