"""Songs playing from the mount, for Home and the Mount page. A song is read to its end and closed within moments,
so the engine rarely lists it as open: the media server's session says it is playing, and the file it plays
(a link in the music folder) says it comes from the mount."""

import os
from typing import Optional

from music import mounts, store, worker


def is_music(session: dict) -> bool:
    return session.get('type') in ('track', 'audio')


def stream(path: str, mount_path: str) -> Optional[dict]:
    """The engine's kind of stream entry for a played file, None when it is not a song on the mount."""
    try:
        real = os.path.realpath(path) if os.path.islink(path) else path
    except OSError:
        return None
    if not real.startswith(mount_path.rstrip('/') + '/'):
        return None
    folder, name = os.path.split(real)
    album = next((a for a in store.all_albums() if path in a['files']), None)
    job = (album or {}).get('job_id') or ''
    return {'folder': os.path.basename(folder), 'file': name, 'protocol': 'debrid' if mounts._torrent(job)[0] else 'usenet', 'job_id': job,
            'rate_bytes': 0, 'bytes_read': 0}


def enabled() -> bool:
    return worker.enabled()
