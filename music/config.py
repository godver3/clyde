"""Settings -> Music, saved with Save Settings: check the music folder and link the Plex / Jellyfin libraries."""

import logging
import os

logger = logging.getLogger(__name__)
QUALITIES = ('flac', 'hires', 'mp3')
SOURCES = ('usenet', 'debrid')


def prepare(new: dict, old: dict) -> str:
    """Make the Music section about to be saved right, in place. Returns why it can't be saved ('' when it can).
    The folder is checked and the libraries linked only when they change, so an old setting never blocks a save."""
    from music import jellyfin, worker
    if 'library_path' in new:
        new['library_path'] = str(new.get('library_path') or '').strip().rstrip('/')
    path = new.get('library_path', old.get('library_path') or '')
    if 'quality' in new and new['quality'] not in QUALITIES:
        new['quality'] = 'flac'
    if 'source' in new and new['source'] not in SOURCES:
        new['source'] = 'usenet'
    for key in ('plex_library', 'jellyfin_library'):
        if key in new:
            new[key] = str(new.get(key) or '')
    path_changed = path != (old.get('library_path') or '')
    if path and path_changed and (not os.path.isabs(path) or not os.path.isdir(path)):
        return 'Music: the folder must be a full path that exists inside the Clyde container.'

    for key, server, link in (('plex_library', 'Plex', worker.link_library), ('jellyfin_library', 'Jellyfin', jellyfin.link_library)):
        library = new.get(key, '')
        if not library or (library == str(old.get(key) or '') and not path_changed):
            continue
        if not path:
            return f'Music: choose a music folder for the {server} library.'
        try:
            new[key] = link(library, path)
        except ValueError as exc:
            return f'Music: {exc}'
        except Exception as exc:
            logger.warning('linking the %s library failed: %s', server, type(exc).__name__)
            return f'Music: {server} refused the change ({type(exc).__name__}). {server} must see the same folder as Clyde.'
    return ''
