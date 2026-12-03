"""The music library on Jellyfin (Finamp and others) or Emby: scans, removals, playlists.

Uses the server from Clyde's Jellyfin/Emby settings. Like with Plex, the server must see the music folder
and the mount at the same paths as Clyde. Works next to Plex.
"""

import logging
from typing import Dict, List, Optional

import requests

from utilities.jellyfin_auth import jellyfin_auth_headers
from utilities.settings import get_setting

logger = logging.getLogger(__name__)


def config() -> tuple:
    return ((get_setting('Debug', 'emby_jellyfin_url', '') or '').strip().rstrip('/'),
            (get_setting('Debug', 'emby_jellyfin_token', '') or '').strip())


def enabled() -> bool:
    return all(config())


def _call(method: str, path: str, json=None, **params):
    url, token = config()
    r = requests.request(method, url + path, params=params, json=json, timeout=30,
                         headers={**jellyfin_auth_headers(token), 'Accept': 'application/json'})
    r.raise_for_status()
    return r.json() if r.content else {}


def _holds(library: dict, path: str) -> bool:
    return any((path + '/').startswith(p.rstrip('/') + '/') for p in library['folders'])


def libraries() -> List[dict]:
    """The server's music libraries."""
    return [{'key': str(f.get('ItemId') or f.get('Id')), 'title': f.get('Name') or '', 'folders': f.get('Locations') or []}
            for f in _call('GET', '/Library/VirtualFolders') if (f.get('CollectionType') or '').lower() == 'music']


def link_library(key: str, path: str) -> str:
    """Make library `key` ('new': create one) use the music folder; returns its key."""
    if key == 'new':
        names = {f.get('Name') for f in _call('GET', '/Library/VirtualFolders')}
        name = next(n for n in ['Music'] + [f'Music {i}' for i in range(2, 99)] if n not in names)
        _call('POST', '/Library/VirtualFolders', json={'LibraryOptions': {'PathInfos': [{'Path': path}]}},
              name=name, collectionType='music', paths=path, refreshLibrary='true')
        logger.info('Jellyfin library %s created for %s', name, path)
        return next((x['key'] for x in libraries() if x['title'] == name), '')
    library = next((x for x in libraries() if x['key'] == key), None)
    if not library:
        raise ValueError('That Jellyfin library does not exist any more.')
    if not _holds(library, path):
        _call('POST', '/Library/VirtualFolders/Paths', json={'Name': library['title'], 'PathInfo': {'Path': path}},
              refreshLibrary='true')
        logger.info('folder %s added to Jellyfin library %s', path, library['title'])
    return key


def _library(path: str) -> Optional[dict]:
    linked = str(get_setting('Music', 'jellyfin_library', '') or '')
    found = [x for x in libraries() if _holds(x, path)]
    return next((x for x in found if x['key'] == linked), found[0] if found else None)


def updated(folder: str, removed: bool = False) -> None:
    """Have the server look at an album's folder again. It drops tracks whose files are gone by itself; a
    DELETE call is never used, because that deletes files."""
    if not enabled():
        return
    try:
        if _library(folder):
            _call('POST', '/Library/Media/Updated',
                  json={'Updates': [{'Path': folder, 'UpdateType': 'Deleted' if removed else 'Created'}]})
        else:
            logger.info('no Jellyfin music library contains %s', folder)
    except Exception as exc:
        logger.warning('Jellyfin scan failed: %s', type(exc).__name__)


def _user() -> str:
    """Playlists belong to a user: the first administrator."""
    return next((u['Id'] for u in _call('GET', '/Users') if (u.get('Policy') or {}).get('IsAdministrator')), '')


def _tracks(library: dict, user: str) -> Dict[str, str]:
    """{file: item id}"""
    out, start = {}, 0
    while True:
        page = _call('GET', f'/Users/{user}/Items', ParentId=library['key'], Recursive='true', IncludeItemTypes='Audio',
                     Fields='Path', StartIndex=start, Limit=500).get('Items', [])
        out.update({i['Path']: i['Id'] for i in page if i.get('Path')})
        if len(page) < 500:
            return out
        start += 500


def playlist(name: str, files: List[str], playlist_id: str, root: str) -> tuple:
    """Create the playlist, or add what it lacks. (its id, every file is on it)"""
    library, user = _library(root), _user()
    if not library or not user:
        return playlist_id, True  # music is not used on this server
    ids = _tracks(library, user)
    want = list(dict.fromkeys(ids[f] for f in files if f in ids))
    if not want:
        return playlist_id, False
    have = set()
    if playlist_id:
        try:
            have = {i['Id'] for i in _call('GET', f'/Playlists/{playlist_id}/Items', UserId=user).get('Items', [])}
        except requests.HTTPError as exc:
            if exc.response is None or exc.response.status_code not in (400, 404):
                raise
            playlist_id = ''  # deleted on the server: make it again
    if not playlist_id:
        playlist_id = _call('POST', '/Playlists', json={'Name': name, 'UserId': user, 'MediaType': 'Audio', 'Ids': []},
                            Name=name, UserId=user, MediaType='Audio').get('Id') or ''
    new = [i for i in want if i not in have]
    for n in range(0, len(new), 50):
        _call('POST', f'/Playlists/{playlist_id}/Items', Ids=','.join(new[n:n + 50]), UserId=user)
    logger.info('Jellyfin playlist %s: %d of %d songs', name, len(want), len(files))
    return playlist_id, len(want) == len(set(files))
