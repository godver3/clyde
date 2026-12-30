"""Clyde Recommends on Jellyfin / Emby: one private playlist per ticked user.

The playlist "Clyde Recommends" is created with that user's id and reconciled
daily; it is deleted when the user is unticked or the feature is switched off.

ASSUMPTIONS (to be verified on a test server, none verified yet):
  E1 POST /Playlists?Name=&Ids=&UserId=&MediaType=Video creates a playlist owned by that user
     and not visible to other users
  E3 DELETE /Items/{id} removes a playlist (Jellyfin and Emby)
  E4 POST /Playlists/{id}/Items?Ids=&UserId= and DELETE /Playlists/{id}/Items?EntryIds= edit it

Verified on a throwaway Jellyfin 12.4 server (2026-11-30): E1 (each user sees only their own
playlist; another user gets 404 opening it by id), E3 and E4. Not verified on Emby.
Jellyfin answers 401 to the legacy X-Emby-Token header, so the Authorization header is sent too.
A Series id added to a playlist is expanded into EVERY episode, so a show is added as one
episode instead: the user's Next Up episode, else the first one. Any entry from that show
counts as the show being in the playlist (no daily churn).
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
        from utilities.jellyfin_auth import jellyfin_auth_headers
        session_headers = {**jellyfin_auth_headers(token), 'Accept': 'application/json'}
        self.session.headers.update(session_headers)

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

    def episode_for(self, series_id: str, user_id: str) -> str:
        """The one episode that stands in for a show: Next Up for this user, else the first."""
        try:
            up = self.req('GET', '/Shows/NextUp', SeriesId=series_id, UserId=user_id, Limit=1).get('Items') or []
            if up:
                return up[0]['Id']
        except requests.RequestException:
            pass
        eps = self.req('GET', f'/Shows/{series_id}/Episodes', UserId=user_id, Limit=1).get('Items') or []
        return eps[0]['Id'] if eps else ''


def _entry_key(entry: dict) -> str:
    """What a playlist entry stands for: its show for an episode, else the item itself."""
    return entry.get('SeriesId') if entry.get('Type') == 'Episode' and entry.get('SeriesId') else entry['Id']


def _server():
    url = (get_setting('Debug', 'emby_jellyfin_url', '') or '').strip().rstrip('/')
    token = (get_setting('Debug', 'emby_jellyfin_token', '') or '').strip()
    return _Server(url, token) if url and token else None


def _reconcile(srv: _Server, state: dict, viewer: dict, ids: dict, ranked: List[dict]) -> int:
    uid = viewer['id'].partition(':')[2]
    desired, shows = [], set()
    for item in ranked:
        sid = ids.get(item['key'])
        if sid and sid not in desired:
            desired.append(sid)
            if item['key'][0] == 'tv':
                shows.add(sid)
        if len(desired) >= cr.ROW_SIZE:
            break

    def playable(sid):
        return srv.episode_for(sid, uid) if sid in shows else sid
    tracked = state.setdefault('emby', {})
    playlist_id = (tracked.get(viewer['id']) or {}).get('playlist')
    if not playlist_id:
        if not desired:
            return 0
        first = [p for p in (playable(d) for d in desired) if p]
        if not first:
            return 0
        made = srv.req('POST', '/Playlists', Name=PLAYLIST_NAME, Ids=','.join(first), UserId=uid,
                       MediaType='Video')
        tracked[viewer['id']] = {'playlist': made.get('Id'), 'user': uid}
        return len(desired)
    entries = srv.playlist_entries(playlist_id, uid)
    have, stale = set(), []
    for e in entries:
        key = _entry_key(e)
        if key in desired and key not in have:
            have.add(key)
        else:
            stale.append(e['PlaylistItemId'])  # no longer wanted, or a second episode of a show
    if stale:
        srv.req('DELETE', f'/Playlists/{playlist_id}/Items', EntryIds=','.join(stale))
    add = [p for p in (playable(d) for d in desired if d not in have) if p]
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
