"""A second movie version gets a Plex {edition-...} tag so Plex keeps it separate."""
import os

import database  # noqa: F401 - app import order (local_library_scan imports in a cycle otherwise)
from utilities.local_library_scan import get_movie_edition_tag, get_symlink_path

DUNE = {'imdb_id': 'tt15239678', 'tmdb_id': '693134', 'title': 'Dune: Part Two', 'year': 2024, 'type': 'movie'}


def _add(conn_factory, version, state, collected=None, original=None, **extra):
    conn = conn_factory()
    row = dict(DUNE, version=version, state=state, collected_at=collected,
               original_collected_at=original, **extra)
    cols = ', '.join(row)
    cur = conn.execute(f'INSERT INTO media_items ({cols}) VALUES ({", ".join("?" * len(row))})',
                       list(row.values()))
    conn.commit()
    item_id = cur.lastrowid
    conn.close()
    return dict(row, id=item_id)


def _on(app_settings, tmp_path=None):
    app_settings['File Management'] = {'separate_versions_as_editions': True}
    if tmp_path is not None:
        app_settings['File Management']['symlinked_files_path'] = str(tmp_path)


def test_off_by_default(app_db, app_settings):
    _add(app_db, '1080p', 'Collected', '2026-05-20 19:34:22')
    new = _add(app_db, '4k', 'Checking')
    assert get_movie_edition_tag(new) == ''


def test_second_version_gets_tag_first_keeps_name(app_db, app_settings):
    _on(app_settings)
    first = _add(app_db, '1080p', 'Collected', '2026-05-20 19:34:22')
    new = _add(app_db, '4k*', 'Checking')
    assert get_movie_edition_tag(new) == ' {edition-4k}'
    assert get_movie_edition_tag(first) == ''


def test_stable_after_both_collected_and_upgrade(app_db, app_settings):
    """An upgrade bumps collected_at; original_collected_at keeps the order."""
    _on(app_settings)
    first = _add(app_db, '1080p', 'Collected', '2026-12-06 10:00:00', original='2026-05-20 19:34:22')
    second = _add(app_db, '4k', 'Collected', '2026-12-05 12:00:00', original='2026-12-05 12:00:00')
    assert get_movie_edition_tag(first) == ''
    assert get_movie_edition_tag(second) == ' {edition-4k}'


def test_same_version_or_alone_or_episode_untouched(app_db, app_settings):
    _on(app_settings)
    alone = _add(app_db, '1080p', 'Checking')
    assert get_movie_edition_tag(alone) == ''
    _add(app_db, '1080p', 'Collected', '2026-05-20 19:34:22')
    assert get_movie_edition_tag(alone) == ''   # same version: upgrade, not a second copy
    assert get_movie_edition_tag(dict(alone, type='episode', version='4k')) == ''


def test_wanted_other_version_does_not_count(app_db, app_settings):
    _on(app_settings)
    _add(app_db, '4k', 'Wanted')
    new = _add(app_db, '1080p', 'Checking')
    assert get_movie_edition_tag(new) == ''


def test_symlink_name_has_tag_before_extension(app_db, app_settings, tmp_path):
    _on(app_settings, tmp_path)
    _add(app_db, '1080p', 'Collected', '2026-05-20 19:34:22')
    new = _add(app_db, '4k', 'Checking', filled_by_file='Dune.Part.Two.2024.2160p.UHD.mkv')
    path = get_symlink_path(new, 'Dune.Part.Two.2024.2160p.UHD.mkv', skip_jikan_lookup=True)
    assert path and path.endswith(' {edition-4k}.mkv'), path
    assert os.path.basename(os.path.dirname(path)) == 'Dune_ Part Two (2024)'
