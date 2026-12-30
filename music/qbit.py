"""qBittorrent (Web API v2) for music downloads on this machine, and the VPN check in front of it.

Settings -> Music -> Local downloads. qBittorrent is meant to run behind a VPN container (gluetun), so the torrent
traffic never leaves without the VPN; Clyde itself stays off the VPN. Works with qBittorrent 4.5 and later (the
"stop when the metadata is in" add option); 5.x renamed pause/resume to stop/start, both are tried.
"""

import logging
import threading
from typing import List, Optional

import requests

from utilities.settings import get_setting

logger = logging.getLogger(__name__)
SECTION = 'Music'
TIMEOUT = 20
ORDERS = ('last', 'first')
MODES = ('albums', 'all', 'off')  # what qBittorrent downloads: albums only (default), albums and songs, nothing


class QbitError(Exception):
    pass


class Client:
    def __init__(self, url: str, username: str = '', password: str = ''):
        self.url = (url or '').strip().rstrip('/')
        self.username, self.password = username or '', password or ''
        self.session = requests.Session()
        self.session.headers['Referer'] = self.url  # qBittorrent's CSRF check wants its own origin
        self._lock = threading.Lock()
        self._logged_in = False

    def _login(self) -> None:
        r = self.session.post(f'{self.url}/api/v2/auth/login', timeout=TIMEOUT,
                              data={'username': self.username, 'password': self.password})
        # 200 "Ok." (4.x), 204 with no body (5.x); "Fails." or 401/403: a wrong login.
        if r.status_code not in (200, 204) or r.text.strip() == 'Fails.':
            raise QbitError('qBittorrent refused the login (check the username and password).'
                            if r.status_code in (200, 401, 403) else f'qBittorrent login failed (HTTP {r.status_code}).')
        self._logged_in = True

    def _call(self, method: str, path: str, **kw) -> requests.Response:
        """One API call; logs in first, and once more when the session has expired (HTTP 403)."""
        with self._lock:
            for attempt in (0, 1):
                if not self._logged_in:
                    self._login()
                r = self.session.request(method, f'{self.url}/api/v2/{path}', timeout=TIMEOUT, **kw)
                if r.status_code == 403 and attempt == 0:
                    self._logged_in = False
                    continue
                return r
        return r

    def _ok(self, method: str, path: str, **kw) -> requests.Response:
        r = self._call(method, path, **kw)
        if r.status_code != 200:
            raise QbitError(f'qBittorrent {path}: HTTP {r.status_code} {r.text[:120]}')
        return r

    def version(self) -> str:
        return self._ok('get', 'app/version').text.strip()

    def ensure_category(self, category: str, save_path: str) -> None:
        r = self._call('post', 'torrents/createCategory', data={'category': category, 'savePath': save_path})
        if r.status_code not in (200, 409):  # 409: it is there already
            raise QbitError(f'qBittorrent would not make the category {category} (HTTP {r.status_code}).')

    def add(self, magnet: str, save_path: str, category: str) -> None:
        """Add a magnet that stops as soon as its file list is in: nothing is downloaded before files are chosen."""
        r = self._ok('post', 'torrents/add', data={
            'urls': magnet, 'savepath': save_path, 'category': category, 'autoTMM': 'false',
            'stopCondition': 'MetadataReceived', 'contentLayout': 'Original'})
        if r.text.strip() == 'Fails.':
            raise QbitError('qBittorrent did not take the torrent.')

    def info(self, info_hash: str) -> Optional[dict]:
        rows = self._ok('get', 'torrents/info', params={'hashes': info_hash}).json()
        return rows[0] if rows else None

    def torrents(self, category: str) -> List[dict]:
        return self._ok('get', 'torrents/info', params={'category': category}).json()

    def files(self, info_hash: str) -> List[dict]:
        """[{index, name, size, progress, priority}]; [] until the metadata is in."""
        r = self._call('get', 'torrents/files', params={'hash': info_hash})
        return r.json() if r.status_code == 200 else []

    def keep_only(self, info_hash: str, keep: List[int], every: List[int]) -> None:
        drop = [i for i in every if i not in set(keep)]
        if drop:
            self._ok('post', 'torrents/filePrio', data={'hash': info_hash, 'id': '|'.join(map(str, drop)), 'priority': 0})
        self._ok('post', 'torrents/filePrio', data={'hash': info_hash, 'id': '|'.join(map(str, keep)), 'priority': 1})

    def share_limits(self, info_hash: str, ratio: float, minutes: int) -> None:
        """ratio / minutes: -1 no limit. qBittorrent stops the torrent when one is reached."""
        # shareLimitAction / shareLimitsMode: required since qBittorrent 5.x (Web API 2.16), ignored by older ones.
        # Stop: the torrent stops at the limit, and local.sweep_seeding takes it out with its files kept.
        self._ok('post', 'torrents/setShareLimits', data={
            'hashes': info_hash, 'ratioLimit': ratio, 'seedingTimeLimit': minutes, 'inactiveSeedingTimeLimit': -1,
            'shareLimitAction': 'Stop', 'shareLimitsMode': 'Default'})

    def start(self, info_hash: str) -> None:
        r = self._call('post', 'torrents/start', data={'hashes': info_hash})  # 5.x
        if r.status_code == 404:
            r = self._call('post', 'torrents/resume', data={'hashes': info_hash})  # 4.x
        if r.status_code != 200:
            raise QbitError(f'qBittorrent would not start the torrent (HTTP {r.status_code}).')

    def delete(self, info_hash: str, delete_files: bool) -> None:
        self._ok('post', 'torrents/delete', data={'hashes': info_hash, 'deleteFiles': 'true' if delete_files else 'false'})


def settings() -> dict:
    def number(key, default):
        try:
            return float(get_setting(SECTION, key, default))
        except (TypeError, ValueError):
            return default
    path = (get_setting(SECTION, 'download_path', '') or '').strip().rstrip('/')
    return {'on': bool(get_setting(SECTION, 'local_download', False)),
            'url': (get_setting(SECTION, 'qbit_url', '') or '').strip(),
            'username': get_setting(SECTION, 'qbit_username', '') or '',
            'password': get_setting(SECTION, 'qbit_password', '') or '',
            'category': (get_setting(SECTION, 'qbit_category', '') or 'clyde-music').strip(),
            'path': path,
            'qbit_path': (get_setting(SECTION, 'qbit_download_path', '') or '').strip().rstrip('/') or path,
            'seed_ratio': number('seed_ratio', 1.0), 'seed_days': number('seed_days', 7),
            # last: when usenet and the debrid service have nothing cached; first: before them (everything downloaded locally)
            'order': next((o for o in ORDERS if o == get_setting(SECTION, 'local_order', 'last')), 'last'),
            'mode': next((m for m in MODES if m == get_setting(SECTION, 'qbit_mode', 'albums')), 'albums'),
            'vpn_url': (get_setting(SECTION, 'vpn_check_url', '') or '').strip().rstrip('/'),
            'vpn_key': get_setting(SECTION, 'vpn_check_key', '') or ''}


_clients: dict = {}


def client(cfg: Optional[dict] = None) -> Client:
    cfg = cfg or settings()
    key = (cfg['url'], cfg['username'], cfg['password'])
    if key not in _clients:
        _clients.clear()
        _clients[key] = Client(*key)
    return _clients[key]


def vpn_status(cfg: Optional[dict] = None) -> tuple:
    """(ok, text). No check set up: (True, ''). Set up: the VPN must be running (gluetun's control server)."""
    cfg = cfg or settings()
    if not cfg['vpn_url']:
        return True, ''
    headers = {'X-API-Key': cfg['vpn_key']} if cfg['vpn_key'] else {}
    try:
        for path in ('/v1/vpn/status', '/v1/openvpn/status'):  # newer gluetun, older gluetun
            r = requests.get(cfg['vpn_url'] + path, headers=headers, timeout=10)
            if r.status_code == 404:
                continue
            if r.status_code in (401, 403):
                return False, 'the VPN check refused the API key'
            status = (r.json() or {}).get('status', '') if r.status_code == 200 else ''
            if status != 'running':
                return False, f'the VPN is {status or "not answering"}'
            ip = requests.get(cfg['vpn_url'] + '/v1/publicip/ip', headers=headers, timeout=10)
            return True, (ip.json() or {}).get('public_ip', '') if ip.status_code == 200 else ''
        return False, 'the VPN check address has no status route'
    except Exception as exc:
        return False, f'the VPN check did not answer ({type(exc).__name__})'
