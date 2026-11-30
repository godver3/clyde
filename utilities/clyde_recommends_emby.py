"""Clyde Recommends on Jellyfin / Emby: one private playlist per ticked user.

The playlist "Clyde Recommends" is created with that user's id and reconciled
daily; it is deleted when the user is unticked or the feature is switched off.

ASSUMPTIONS (to be verified on a test server, none verified yet):
  E1 POST /Playlists?Name=&Ids=&UserId=&MediaType=Video creates a playlist owned by that user
     and not visible to other users
  E2 a playlist accepts Series ids (Jellyfin/Emby expand them when playing)
  E3 DELETE /Items/{id} removes a playlist (Jellyfin and Emby)
  E4 POST /Playlists/{id}/Items?Ids=&UserId= and DELETE /Playlists/{id}/Items?EntryIds= edit it
"""

import logging
from datetime import datetime
from typing import List

import requests

from utilities import clyde_recommends as cr
from utilities.settings import get_setting

logger = logging.getLogger(__name__)

PLAYLIST_NAME = 'Clyde Recommends'
_TYPE = {'Movie': 'movie', 'Series': 'tv'}


class _Server:
    def __init__(self, url: str, token: str):
        self.url = url
        self.session = requests.Session()
        self.session.headers.update({'X-Emby-Token': token, 'Accept': 'application/json'})

    def req(self, method: str, path: str, **params):
        r = self.session.request(method, f'{self.url}{path}', params=params, timeout=30)
        r.raise_for_status()
        return r.json() if r.content else {}

    def library_ids(self, user_id: str) -> dict:
        """{(media_type, tmdb_id): server item id} for what this user can see."""
        out = {}
        items = self.req('GET', f'/Users/{user_id}/Items', Recursive='true', IncludeItemTypes='Movie,Series',
                         Fields='ProviderIds').get('Items', [])
        for it in items:
            tmdb = {k.lower(): v for k, v in (it.get('ProviderIds') or {}).items()}.get('tmdb')
            if tmdb and it.get('Type') in _TYPE:
                out[(_TYPE[it['Type']], str(tmdb))] = it['Id']
        return out

    def playlist_entries(self, playlist_id: str, user_id: str) -> List[dict]:
        return self.req('GET', f'/Playlists/{playlist_id}/Items', UserId=user_id).get('Items', [])


def _server():
    url = (get_setting('Debug', 'emby_jellyfin_url', '') or '').strip().rstrip('/')
    token = (get_setting('Debug', 'emby_jellyfin_token', '') or '').strip()
    return _Server(url, token) if url and token else None


def _reconcile(srv: _Server, state: dict, viewer: dict, ids: dict, ranked: List[dict]) -> int:
    uid = viewer['id'].partition(':')[2]
    desired = []
    for item in ranked:
        sid = ids.get(item['key'])
        if sid and sid not in desired:
            desired.append(sid)
        if len(desired) >= cr.ROW_SIZE:
            break
    tracked = state.setdefault('emby', {})
    playlist_id = (tracked.get(viewer['id']) or {}).get('playlist')
    if not playlist_id:
        if not desired:
            return 0
        made = srv.req('POST', '/Playlists', Name=PLAYLIST_NAME, Ids=','.join(desired), UserId=uid,
                       MediaType='Video')
        tracked[viewer['id']] = {'playlist': made.get('Id'), 'user': uid}
        return len(desired)
    entries = srv.playlist_entries(playlist_id, uid)
    have = [e['Id'] for e in entries]
    stale = [e['PlaylistItemId'] for e in entries if e['Id'] not in desired]
    if stale:
        srv.req('DELETE', f'/Playlists/{playlist_id}/Items', EntryIds=','.join(stale))
    add = [d for d in desired if d not in have]
    if add:
        srv.req('POST', f'/Playlists/{playlist_id}/Items', Ids=','.join(add), UserId=uid)
    return len(desired)


def sync(state: dict, viewers: List[dict], now: datetime, users: dict, messages: List[str]) -> None:
    tracked = state.setdefault('emby', {})
    if not viewers and not tracked:
        return
    srv = _server()
    if not srv:
        if viewers:
            messages.append('Jellyfin/Emby URL or token not set')
        return
    keep = set()
    for v in viewers:
        keep.add(v['id'])
        try:
            uid = v['id'].partition(':')[2]
            ranked = cr.build_for_viewer(v['id'])
            count = _reconcile(srv, state, v, srv.library_ids(uid), ranked)
            users[v['id']] = {'name': v['name'], 'count': count,
                              'last_refresh': now.strftime('%Y-%m-%dT%H:%M:%S'), 'error': False}
        except Exception as e:
            users[v['id']] = {'name': v['name'], 'count': 0, 'last_refresh': None, 'error': True}
            messages.append(f"{v['name']}: {e}")
            logger.warning(f"[ClydeRecommends] Playlist for {v['name']} failed: {e}")
    for vid in [k for k in tracked if k not in keep]:
        try:
            if tracked[vid].get('playlist'):
                srv.req('DELETE', f"/Items/{tracked[vid]['playlist']}")
            tracked.pop(vid)
        except Exception as e:
            messages.append(f'Could not remove playlist for {vid}: {e}')
