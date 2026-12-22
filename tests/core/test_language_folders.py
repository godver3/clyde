"""Language folder rules: route titles to a type folder by original language / country."""
import os
from unittest import mock

import database  # noqa: F401 - app import order (local_library_scan imports in a cycle otherwise)
from utilities import language_folders as lf
from utilities.local_library_scan import get_symlink_path

RULES = """
# comment
ko | kr | any | Korean_Movies | Korean_TV_Shows
hi, pa ; te | in | no | Bollywood_Movies |
ja | | yes | Anime JP |
"""

RRR = {'imdb_id': 'tt8178634', 'tmdb_id': '579974', 'title': 'RRR', 'year': 2022, 'type': 'movie',
       'version': '1080p', 'state': 'Checking', 'country': 'in', 'genres': '["Action", "Drama"]'}


def test_parse_rules_skips_bad_lines():
    rules = lf.parse_rules(RULES + "\nxx | | maybe | A | B\n | | any | A | B\nfr | | any | |\na|b|c|d|e|f\n")
    assert [r['line'] for r in rules] == [3, 4, 5]
    assert rules[1]['languages'] == ['hi', 'pa', 'te'] and rules[1]['anime'] is False
    assert rules[1]['shows_folder'] == ''


def test_match_language_country_fallback_and_anime():
    rules = lf.parse_rules(RULES)
    assert lf.match_rule(rules, 'movie', 'ko', None, False)['folder'] == 'Korean_Movies'
    assert lf.match_rule(rules, 'show', 'KO', None, False)['folder'] == 'Korean_TV_Shows'
    # TMDB says English but it's an Indian production
    assert lf.match_rule(rules, 'movie', 'en', 'IN', False)['folder'] == 'Bollywood_Movies'
    # blank shows folder falls through
    assert lf.match_rule(rules, 'show', 'hi', None, False) is None
    # anime: Japanese anime matches, Japanese live action doesn't; Hindi rule excludes anime
    assert lf.match_rule(rules, 'movie', 'ja', None, True)['folder'] == 'Anime JP'
    assert lf.match_rule(rules, 'movie', 'ja', None, False) is None
    assert lf.match_rule(rules, 'movie', 'hi', None, True) is None
    assert lf.match_rule(rules, 'movie', None, None, False) is None


def test_off_by_default(app_settings):
    app_settings['File Management'] = {'language_folder_rules': RULES}
    assert lf.enabled_rules() == []


def _add(conn_factory, **row):
    conn = conn_factory()
    cur = conn.execute(f'INSERT INTO media_items ({", ".join(row)}) VALUES ({", ".join("?" * len(row))})',
                       list(row.values()))
    conn.commit()
    conn.close()
    return dict(row, id=cur.lastrowid)


def _on(app_settings, tmp_path):
    app_settings['File Management'] = {'enable_language_folder_rules': True, 'language_folder_rules': RULES,
                                       'symlinked_files_path': str(tmp_path), 'symlink_organize_by_type': True}


def _path(item):
    with mock.patch('utilities.anime_detection.original_language', return_value='te'):
        return get_symlink_path(item, 'RRR.2022.1080p.mkv', skip_jikan_lookup=True)


def test_symlink_path_uses_rule_folder(app_db, app_settings, tmp_path):
    _on(app_settings, tmp_path)
    item = _add(app_db, **RRR)
    path = _path(item)
    assert os.path.relpath(path, str(tmp_path)).split(os.sep)[0] == 'Bollywood_Movies', path


def test_off_uses_normal_folder(app_db, app_settings, tmp_path):
    _on(app_settings, tmp_path)
    app_settings['File Management']['enable_language_folder_rules'] = False
    item = _add(app_db, **RRR)
    assert os.path.relpath(_path(item), str(tmp_path)).split(os.sep)[0] == 'Movies'


def test_picked_folder_wins(app_db, app_settings, tmp_path):
    _on(app_settings, tmp_path)
    item = _add(app_db, **RRR, selected_folder='Movies', selected_folder_is_custom=False)
    assert os.path.relpath(_path(item), str(tmp_path)).split(os.sep)[0] == 'Movies'


def test_already_linked_elsewhere_stays(app_db, app_settings, tmp_path):
    _on(app_settings, tmp_path)
    _add(app_db, **dict(RRR, version='4k', state='Collected',
                        location_on_disk=os.path.join(str(tmp_path), 'Movies', 'RRR (2022)', 'RRR.mkv')))
    item = _add(app_db, **RRR)
    assert os.path.relpath(_path(item), str(tmp_path)).split(os.sep)[0] == 'Movies'


def test_already_linked_in_rule_folder_keeps_using_it(app_db, app_settings, tmp_path):
    _on(app_settings, tmp_path)
    _add(app_db, **dict(RRR, version='4k', state='Collected',
                        location_on_disk=os.path.join(str(tmp_path), 'Bollywood_Movies', 'RRR (2022)', 'RRR.mkv')))
    item = _add(app_db, **RRR)
    assert os.path.relpath(_path(item), str(tmp_path)).split(os.sep)[0] == 'Bollywood_Movies'
