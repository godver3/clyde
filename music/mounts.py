"""Where releases go: the built-in mount, or an external cli_mount. worker.py only uses these methods."""

import os
import re
import time
from typing import List, Optional, Tuple

from utilities.settings import get_setting

READY, WAITING, GONE = 'ready', 'waiting', 'gone'
DEAD = 'dead'  # the mount failed the release for good (retryable=false): proof it is no use, not a timeout
CATEGORY = 'music'


def get():
    """The mount music uses, or None."""
    from utilities.mount_debrid import engine_holds_debrid
    if engine_holds_debrid(get_setting):
        return Builtin()
    up = get_setting('Usenet Provider') or {}
    if up.get('enabled') and (up.get('provider') or 'climount').strip().lower() == 'climount':
        return CliMount()
    return None


def _torrent(job: str) -> tuple:
    """(provider, torrent id) of a debrid job "<key>-<id>", or (None, '')."""
    from utilities import mount_debrid
    for p in mount_debrid.providers():
        key = mount_debrid.provider_key(p) + '-'
        if job.startswith(key):
            return p, job[len(key):]
    return None, ''


def _audio(paths: List[str]) -> List[str]:
    from debrid.common import is_audio_file
    return [p for p in paths if is_audio_file(p)]


class Builtin:
    def __init__(self):
        from usenet.builtin_client import BuiltinClient
        self.client = BuiltinClient()
        self.why = {}  # job -> the engine's error, for a DEAD job

    def usenet(self) -> bool:
        return self.client.is_enabled()

    def problem(self) -> str:
        return ''

    def add_nzb(self, url: str, name: str) -> str:
        return self.client.add_nzb(url, title=name, category=CATEGORY) or ''

    def add_torrent(self, p, torrent_id: str, found: tuple) -> bool:
        from utilities import mount_debrid
        key = mount_debrid.provider_key(p)
        code, _ = mount_debrid._register(self.client, key, {'id': torrent_id}, f'{key}-{torrent_id}', *found)
        return code in (201, 409)  # 409: the account sync was faster

    def files(self, job: str, name: str = '') -> Tuple[str, List[str]]:
        code, body = self.client._call('GET', f'/jobs/{job}', timeout=15)
        status = (body or {}).get('status')
        if code == 200 and status == 'ready' and body.get('path'):
            return READY, _audio([e['path'] for e in body.get('entries') or []])
        if code == 200 and status == 'failed' and not body.get('retryable'):
            self.why[job] = body.get('error') or ''
            return DEAD, []
        return (GONE if code == 404 or status == 'failed' else WAITING), []

    def drop(self, job: str) -> None:
        if _torrent(job)[0]:
            self.client._call('DELETE', f'/jobs/{job}')
        else:
            self.client.remove_nzb_exact(job)


class CliMount:
    """cli_mount shows usenet jobs and the debrid account's torrents as folders under __all__."""

    def __init__(self):
        from usenet.climount_client import CliMountClient
        self.client = CliMountClient()
        self.since = {}  # job -> when it was first seen finished

    def usenet(self) -> bool:
        return self.client.is_enabled()

    def root(self) -> str:
        path = (get_setting('File Management', 'original_files_path', '') or '').rstrip('/')
        if path and os.path.isdir(path):
            return path
        return (get_setting('Usenet Provider', 'mount_path', '') or '/debrid').rstrip('/') + '/__all__'

    def problem(self) -> str:
        if not os.path.isdir(self.root()):
            return f'The cli_mount folder {self.root()} was not found.'
        code, body = self.client._call('get', '/api/config', timeout=10)
        types = [str(t).lower().lstrip('.') for t in (body or {}).get('allowed_file_types') or []] if code == 200 and isinstance(body, dict) else []
        if types and 'flac' not in types and 'mp3' not in types:
            return 'cli_mount hides audio: add flac, mp3 and m4a to its allowed file types.'
        return ''

    def add_nzb(self, url: str, name: str) -> str:
        return self.client.add_nzb(url, title=name, category=CATEGORY) or ''

    def add_torrent(self, p, torrent_id: str, found: tuple) -> bool:
        return True  # cli_mount follows the account itself

    def _folder(self, names: List[str]) -> str:
        """The release's folder: cli_mount can drop an extension or clean characters."""
        root = self.root()
        for n in filter(None, names):
            for c in (n, os.path.splitext(n)[0]):
                if c not in ('.', '..') and '/' not in c and os.path.isdir(os.path.join(root, c)):
                    return os.path.join(root, c)
        want = {re.sub(r'[\W_]+', '', n).lower() for n in names if n}
        try:
            return next((os.path.join(root, d) for d in os.listdir(root) if re.sub(r'[\W_]+', '', d).lower() in want), '')
        except OSError:
            return ''

    def files(self, job: str, name: str = '') -> Tuple[str, List[str]]:
        p, torrent_id = _torrent(job)
        if p:
            found = p.mount_files(torrent_id)
            if not found:
                return GONE, []
            names = [found[0]]
        else:
            status = self.client.get_job_status(job)
            if not status:
                return WAITING, []
            if status['state'] == 'failed':
                return GONE, []
            if status['state'] == 'downloading':  # a finished job can also be "unknown" (pausedUP): its folder tells
                return WAITING, []
            names = [status.get('name') or '', name]
        folder = self._folder(names)
        out = _audio([os.path.join(d, f) for d, _, fs in os.walk(folder) for f in fs]) if folder else []
        if out:
            return READY, out
        # Finished without audio (a broken or wrong post), or its folder never appears.
        waited = time.time() - self.since.setdefault(job, time.time())
        return (GONE if waited > (15 if folder and os.listdir(folder) else 180) else WAITING), []

    def drop(self, job: str) -> None:
        if not _torrent(job)[0]:
            self.client.remove_nzb_exact(job)


class Local:
    """Files downloaded on this machine (music/local.py): ready as they are. worker._finish takes it like a mount."""

    def __init__(self, paths: List[str]):
        self.paths, self.why = paths, {}

    def files(self, job: str, name: str = '') -> Tuple[str, List[str]]:
        found = _audio([p for p in self.paths if os.path.isfile(p)])
        return (READY, found) if found else (GONE, [])

    def drop(self, job: str) -> None:
        pass


def selected() -> Optional[str]:
    m = get()
    return type(m).__name__ if m else None
