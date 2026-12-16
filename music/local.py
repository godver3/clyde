"""Music no one has cached, downloaded by qBittorrent on this machine (Settings -> Music -> Local downloads, opt-in).

Used only after every cached source failed. An album request downloads the album; a song of an import or request
keeps only that song's file. The torrent's other files are never downloaded (it is added to stop once its file list
is in). Finished files are linked into the library like streamed ones (worker._finish: length and tag checks, Plex /
Jellyfin, playlists, notifications); the links point at the downloaded files, so seeding goes on. qBittorrent stops
the torrent at the seeding limits; the watcher then removes it from qBittorrent and keeps the files.
Runs in worker.check_downloads (every 2 minutes).
"""

import logging
import os
import shutil
import time
from typing import List, Optional

from music import match, mounts, qbit, retry, store

logger = logging.getLogger(__name__)
PREFIX = 'qbit-'  # job ids of local downloads: qbit-<hash>
AT_ONCE = 10  # mostly waiting for file lists (no bandwidth); the downloads themselves are small
TRIES = 4  # torrents tried per album or song
STALLED = 6 * 3600  # no progress for this long: the next torrent
METADATA_WAIT = 30 * 60  # no file list after this long (no peers): the next torrent
NO_SEEDERS_WAIT = 3 * 60  # ...or after this long when its trackers report no seeder (they answer within a minute)
SEEDERS = 3


def can_download(song: bool = False) -> bool:
    """Local downloads switched on, with a source set up (Soulseek, or qBittorrent for this kind: Settings -> Music ->
    Use qBittorrent for), and music can run at all. song: for a single song."""
    from music import slsk, worker
    if not qbit.settings()['on'] or worker.unavailable_for_local():
        return False
    return slsk.available() or qbit_for(song)


def _qbit_ready() -> bool:
    cfg = qbit.settings()
    return cfg['on'] and bool(cfg['url'] and cfg['path']) and cfg['mode'] != 'off'


def qbit_for(song: bool) -> bool:
    """Whether qBittorrent downloads this kind: albums only (the default; songs stop after Soulseek, where torrents
    rarely have them), albums and songs, or nothing."""
    return _qbit_ready() and (not song or qbit.settings()['mode'] == 'all')


def order() -> str:
    """Where local downloads come (qbit.ORDERS); 'last' by default."""
    return qbit.settings()['order']


def first() -> bool:
    """Local downloads before any cached source (someone who wants real files)."""
    return order() == 'first' and can_download()


def queue(mbid: str, import_id: Optional[int] = None, pos: Optional[int] = None, pick: Optional[dict] = None) -> None:
    """pick: a release picked by hand (Search releases), the only one tried."""
    store.add_download(mbid, import_id, pos, via='local')
    if pick:
        import json
        store.update_download(mbid, pick=json.dumps(pick))
    store.update(mbid, state=store.DOWNLOADING, error='Waiting for a free download slot.')


def job_hash(job: str) -> str:
    return job[len(PREFIX):] if job and job.startswith(PREFIX) else ''


def folder(info_hash: str, cfg: Optional[dict] = None) -> str:
    """Where a torrent's files are, as Clyde sees them: one folder per torrent."""
    return os.path.join((cfg or qbit.settings())['path'], info_hash)


# ---- picking torrents -------------------------------------------------------------------------------------------

def _album_candidates(album: dict, cfg: dict) -> List[dict]:
    """Torrents of the album, cached or not: the wanted quality first (others too when fallback is on), then
    the most seeders."""
    from music import worker
    wcfg = worker.settings()
    title = match.plain(album['title'])
    credit = album.get('credit') or album['artist']
    first = album['artist'] if album.get('credit') else match.primary_artist(album['artist'])
    info = {'min_tracks': max(1, len(album.get('tracks') or []))}
    results, found = [], []
    for q in worker._queries(credit, title, first):
        results += worker.search_torrents(*q)
        found = match.rank(results, first, title, info['min_tracks'], wcfg['quality'], album['tried'], credit=credit)
        if found:
            break
    if not wcfg.get('fallback', True):
        found = [r for r in found if r['quality'] == wcfg['quality']]
    out = store.dead([r['key'] for r in found])
    found = [r for r in found if r['key'] not in out and r.get('seeders', 0) >= SEEDERS and not worker.not_wanted(r)]
    order = {q: n for n, q in enumerate(dict.fromkeys(r['quality'] for r in found))}  # rank's quality order
    return sorted(found, key=lambda r: (order[r['quality']], -r.get('seeders', 0)))


def _candidates(album: dict, cfg: dict) -> List[dict]:
    from music import worker
    if album['only']:
        return worker._download_candidates(album)  # artist torrents and chart packs that hold the song
    return _album_candidates(album, cfg)


def _wanted_files(album: dict, files: List[dict]) -> List[dict]:
    names = [f['name'] for f in files]
    if album['only']:
        keep = set(match.song_files(names, album['artist'], album['only'][0])[:1])
    else:
        keep = {n for n in names if _is_audio(n) or n.lower().endswith('.cue')}
    return [f for f in files if f['name'] in keep]


def _is_audio(name: str) -> bool:
    from debrid.common import is_audio_file
    return is_audio_file(name)


# ---- the watcher ------------------------------------------------------------------------------------------------

def check(rows: List[dict]) -> None:
    """Start waiting downloads while there are free slots, move the running ones on. rows: via='local'."""
    from music import slsk
    cfg = qbit.settings()
    if not rows or not can_download():
        return
    ok, why = qbit.vpn_status(cfg)
    if not ok:
        logger.warning('local downloads wait: %s', why)
        return
    qb = qbit.client(cfg) if _qbit_ready() else None
    if qb:
        try:
            qb.ensure_category(cfg['category'], cfg['qbit_path'])
        except Exception as exc:
            logger.warning('qBittorrent: %s', exc)
            qb = None
    scfg = slsk.settings()
    soulseek = slsk.available(scfg)
    busy, searches = sum(1 for d in rows if d['hash'] or d.get('slsk')), 0
    for d in rows:
        album = store.get(d['mbid'])
        if not album:
            store.drop_download(d['mbid'])
            continue
        try:
            if d.get('slsk'):
                _slsk_move_on(scfg, album, d)
            elif d['hash']:
                if qb and album['only'] and not d.get('pick') and not qbit_for(True):
                    # Songs are not downloaded with qBittorrent any more (Use qBittorrent for: Albums only)
                    _remove_torrent(qb, d['hash'], cfg)
                    store.update_download(album['mbid'], hash='', release_key='', selected=0, progress=0, started=0, moved_at=0)
                    _give_up(album, d, 'no one on Soulseek has it (qBittorrent is for albums only)')
                elif qb:
                    _move_on(qb, cfg, album, d)
            elif busy < AT_ONCE:
                # Soulseek first (exact files, lengths known before downloading), once per item; then torrents.
                if soulseek and SLSK_ROUND not in album['tried'] and not d.get('pick') and searches < SLSK_SEARCHES:
                    searches += 1
                    if _slsk_start(scfg, album, d):
                        busy += 1
                        continue
                    album = store.get(d['mbid'])
                # A torrent picked by hand is downloaded whatever qBittorrent is used for.
                if not qb or not (d.get('pick') or qbit_for(bool(album['only']))):
                    if not soulseek or SLSK_ROUND in album['tried']:
                        _give_up(album, d, 'no one on Soulseek has it')
                    continue
                started = _start(qb, cfg, album, d)
                if started:
                    busy += 1
                elif started is False:
                    _give_up(album, d, 'no torrent with enough seeders has it' + (' (nor anyone on Soulseek)' if soulseek else ''))
        except (qbit.QbitError, slsk.SlskError) as exc:
            logger.warning('%s - %s: %s', album['artist'], album['title'], exc)


# ---- Soulseek (music/slsk.py) ------------------------------------------------------------------------------------
SLSK_ROUND = 'slsk:done'  # in an item's tried list: its Soulseek round is over (torrents next)
SLSK_SEARCHES = 3  # Soulseek searches per watcher round (each takes ~25 s)


def _slsk_start(scfg: dict, album: dict, d: dict) -> bool:
    """Download the item from the best Soulseek user not tried yet. False: none left (its round is over)."""
    from music import slsk, worker
    wcfg = worker.settings()
    tried = list(album['tried'])
    users = {t[5:] for t in tried if t.startswith('slsk:') and t != SLSK_ROUND}
    if album['only']:
        song = album['only'][0]
        ms = next((t.get('ms') or 0 for t in album['tracks'] if t['title'] == song), 0)
        found, answered = slsk.find_song(scfg, album['artist'], song, ms, wcfg['quality'], wcfg.get('other_versions'))
    else:
        found, answered = slsk.find_album(scfg, album['artist'], match.plain(album['title']), len(album['tracks'] or []), wcfg['quality'])
    results = range(answered)  # how many answered, for the log
    found = [c for c in found if c['username'] not in users]
    if not found or len(users) >= slsk.TRIES:
        store.update(album['mbid'], tried=tried + [SLSK_ROUND])
        logger.info('%s - %s: no one on Soulseek has it (%d answered)', album['artist'],
                    album['only'][0] if album['only'] else album['title'], len(results))
        return False
    pick = found[0]
    slsk.download(scfg, pick)
    now = time.time()
    store.update(album['mbid'], tried=tried + ['slsk:' + pick['username']], job_id='slsk-' + pick['username'],
                 release_name=f"{pick['name']} (Soulseek: {pick['username']})", quality=pick['quality'], state=store.DOWNLOADING,
                 error='Downloading on Soulseek: waiting for the user.')
    store.update_download(album['mbid'], slsk=slsk.encode(pick), started=now, moved_at=now, progress=0, selected=0)
    logger.info('%s - %s: no cached copy, Soulseek user %s sends %s (%s%s)', album['artist'],
                album['only'][0] if album['only'] else album['title'], pick['username'], pick['name'], pick['quality'],
                '' if pick['exact'] else ', another version')
    return True


def start_slsk_pick(mbid: str, pick: dict) -> None:
    """Search releases: download from the Soulseek user picked by hand."""
    from music import slsk
    scfg = slsk.settings()
    slsk.download(scfg, pick)
    now = time.time()
    store.update(mbid, tried=['slsk:' + pick['username'], SLSK_ROUND], job_id='slsk-' + pick['username'],
                 release_name=f"{pick['name']} (Soulseek: {pick['username']})", quality=pick.get('quality') or '',
                 state=store.DOWNLOADING, error='Downloading on Soulseek: waiting for the user.')
    store.update_download(mbid, slsk=slsk.encode(pick), started=now, moved_at=now, progress=0, selected=0)


def _slsk_move_on(scfg: dict, album: dict, d: dict) -> None:
    import json
    from music import slsk
    pick, now = json.loads(d['slsk']), time.time()
    wanted = {f['filename'] for f in pick['files']}
    rows = [t for t in slsk.transfers(scfg, pick['username']) if t['filename'] in wanted]
    states = [str(t.get('state') or '') for t in rows]
    if not rows or any(s for s in states if 'Completed' in s and 'Succeeded' not in s):
        return _slsk_next(scfg, album, d, pick, 'the transfer failed' if rows else 'the transfer is gone')
    if all('Succeeded' in s for s in states):
        paths = [slsk.local_path(scfg, f) for f in wanted]
        if all(paths):
            return _slsk_done(scfg, album, d, pick, paths)
        return _slsk_next(scfg, album, d, pick, 'the files are not where slskd put them')
    size = sum(f['size'] for f in pick['files']) or 1
    progress = sum(int(t.get('bytesTransferred') or 0) for t in rows) / size
    if progress > d['progress'] + 1e-6:
        store.update_download(album['mbid'], progress=progress, moved_at=now, selected=1)
        store.update(album['mbid'], error=f'Downloading on Soulseek: {int(progress * 100)}%')
    elif not d['selected'] and now - d['started'] > slsk.QUEUED_WAIT:
        return _slsk_next(scfg, album, d, pick, f'the user did not start sending in {slsk.QUEUED_WAIT // 60} min')
    elif d['selected'] and now - d['moved_at'] > slsk.STALLED:
        return _slsk_next(scfg, album, d, pick, f'no progress in {slsk.STALLED // 60} min')


def _slsk_done(scfg: dict, album: dict, d: dict, pick: dict, paths: List[str]) -> None:
    from music import worker
    store.update(album['mbid'], state=store.WORKING, error='')
    info = {'tracks': album['tracks'], 'min_tracks': 1 if album['only'] else max(1, int(len(album['tracks'] or []) * 0.9))}
    if worker._finish(mounts.Local(paths), store.get(album['mbid']), 'slsk-' + pick['username'], info, worker.settings()):
        store.drop_download(album['mbid'])
        if d['import_id'] is not None:
            worker._download_done(album, d)
        logger.info('%s - %s: downloaded from Soulseek, in the library', album['artist'],
                    album['only'][0] if album['only'] else album['title'])
        return
    for p in paths:
        _remove_file(p, scfg)
    _slsk_next(scfg, album, d, pick, 'downloaded, but it is not the right music')


def _slsk_next(scfg: dict, album: dict, d: dict, pick: dict, why: str) -> None:
    from music import slsk
    logger.info('%s (Soulseek: %s): %s', pick.get('name'), pick['username'], why)
    slsk.cancel(scfg, pick['username'], [f['filename'] for f in pick['files']])
    store.update_download(album['mbid'], slsk='', progress=0, started=0, moved_at=0, selected=0)
    store.update(album['mbid'], job_id='', release_name='', state=store.DOWNLOADING, error='Waiting for a free download slot.')


def _remove_file(path: str, scfg: dict) -> None:
    """Only ever inside the Soulseek download folder."""
    root = os.path.realpath(scfg['path'])
    real = os.path.realpath(path)
    if scfg['path'] and real.startswith(root + os.sep) and os.path.isfile(real):
        os.remove(real)


def forget_soulseek_files(links: List[str]) -> None:
    """An album removed from the library: the Soulseek files its links point at go too."""
    from music import slsk
    scfg = slsk.settings()
    for link in links:
        try:
            target = os.readlink(link) if os.path.islink(link) else ''
        except OSError:
            target = ''
        if target:
            _remove_file(target, scfg)


def _start(qb, cfg: dict, album: dict, d: Optional[dict] = None) -> Optional[bool]:
    """True: a torrent was added. False: none left to try. None: later."""
    import json
    from music import worker
    tried = list(album['tried'])
    picked = json.loads((d or {}).get('pick') or 'null')
    fresh = [r for r in ([picked] if picked else _candidates(album, cfg))
             if r['key'] not in tried and (r.get('hash') or r['key']) not in tried]
    for r in fresh[:max(0, TRIES - len(tried))]:
        magnet = worker._magnet(r)
        h = worker._hash({**r, 'magnet': magnet})
        tried.append((r.get('hash') or r['key']) if album['only'] else r['key'])
        store.update(album['mbid'], tried=tried)
        if not magnet or not h:
            continue
        if qb.info(h):  # already in qBittorrent (another song of the same pack): not taken over
            continue
        qb.add(magnet, os.path.join(cfg['qbit_path'], h), cfg['category'])
        now = time.time()
        store.update_download(album['mbid'], hash=h, release_key=r['key'], started=now, moved_at=now, selected=0, progress=0)
        store.update(album['mbid'], job_id=PREFIX + h, release_name=r['name'], quality=r['quality'], state=store.DOWNLOADING,
                     error='Downloading on qBittorrent: waiting for the file list.')
        logger.info('%s - %s: no cached copy, qBittorrent downloads %s (%s seeders)', album['artist'],
                    album['only'][0] if album['only'] else album['title'], r['name'], r.get('seeders', 0))
        return True
    return False


def _move_on(qb, cfg: dict, album: dict, d: dict) -> None:
    h, now = d['hash'], time.time()
    info = qb.info(h)
    if not info or info.get('state') in ('error', 'missingFiles'):
        if info:
            from music import worker
            worker._add_not_wanted({'magnet': '', 'hash': h}, album['release_name'])
        return _next(qb, album, d, f"{(info or {}).get('state', 'gone')} in qBittorrent")
    if not d['selected']:
        files = qb.files(h)
        if not files:
            if now - d['started'] > METADATA_WAIT:
                return _next(qb, album, d, 'no file list (no peers)')
            # The trackers know of no seeder at all (Jackett's seeder counts are often old): the next torrent.
            if now - d['started'] > NO_SEEDERS_WAIT and not info.get('num_complete') and not info.get('num_seeds'):
                return _next(qb, album, d, 'its trackers know of no seeder')
            return
        store.keep_listing(h, [f['name'] for f in files])  # a pack is looked into once
        keep = _wanted_files(album, files)
        if not keep:
            return _next(qb, album, d, 'the song is not in it' if album['only'] else 'no audio files in it')
        qb.keep_only(h, [f['index'] for f in keep], [f['index'] for f in files])
        qb.share_limits(h, *_limits(cfg))
        qb.start(h)
        store.update_download(album['mbid'], selected=1, moved_at=now)
        store.update(album['mbid'], error='Downloading on qBittorrent: 0%')
        return
    files = [f for f in qb.files(h) if f.get('priority')]
    size = sum(f['size'] for f in files) or 1
    progress = sum(f['size'] * f['progress'] for f in files) / size
    if progress > d['progress'] + 1e-6:
        store.update_download(album['mbid'], progress=progress, moved_at=now)
        store.update(album['mbid'], error=f'Downloading on qBittorrent: {int(progress * 100)}%')
    elif now - d['moved_at'] > STALLED:
        return _next(qb, album, d, f'no progress in {STALLED // 3600} h ({int(progress * 100)}%)')
    if files and all(f['progress'] >= 1 for f in files):
        _done(qb, cfg, album, d, [os.path.join(folder(h, cfg), f['name']) for f in files])


def _done(qb, cfg: dict, album: dict, d: dict, paths: List[str]) -> None:
    from music import worker
    h = d['hash']
    store.update(album['mbid'], state=store.WORKING, error='')
    info = {'tracks': album['tracks'], 'min_tracks': 1 if album['only'] else max(1, int(len(album['tracks'] or []) * 0.9))}
    if worker._finish(mounts.Local(paths), store.get(album['mbid']), PREFIX + h, info, worker.settings(), d['release_key']):
        store.drop_download(album['mbid'])
        if d['import_id'] is not None:
            worker._download_done(album, d)
        if _limits(cfg) == (0, 0):  # no seeding
            qb.delete(h, False)
        logger.info('%s - %s: downloaded by qBittorrent, in the library', album['artist'],
                    album['only'][0] if album['only'] else album['title'])
        return
    _next(qb, album, d, 'downloaded, but it is not the right music')


def _next(qb, album: dict, d: dict, why: str) -> None:
    """This torrent is no use: remove it with its files; the next one on the next round."""
    logger.info('%s: %s', album['release_name'] or d['hash'], why)
    _remove_torrent(qb, d['hash'], qbit.settings())
    store.update_download(album['mbid'], hash='', release_key='', selected=0, progress=0, started=0, moved_at=0)
    store.update(album['mbid'], job_id='', release_name='', state=store.DOWNLOADING, error='Waiting for a free download slot.')


def _give_up(album: dict, d: dict, why: str) -> None:
    from music import worker
    store.drop_download(album['mbid'])
    if d['import_id'] is not None:
        return worker._download_failed(album, d, why)
    logger.info('%s - %s: %s', album['artist'], album['title'], why)
    retry.fail_album(album['mbid'], f'No release found; {why}.')


def _limits(cfg: dict) -> tuple:
    """(ratio, minutes) for qBittorrent: -1 no limit; 0 and 0: no seeding."""
    ratio, days = cfg['seed_ratio'], cfg['seed_days']
    if ratio == 0 or days == 0:
        return 0, 0
    return (ratio if ratio > 0 else -1), (int(days * 1440) if days > 0 else -1)


def _linked_files(info_hash: str, cfg: dict) -> set:
    """Files of this torrent's folder that library links point at. One torrent (a chart pack, a discography) can
    give several songs or albums: removing it for one must not take the others' files."""
    root = os.path.realpath(folder(info_hash, cfg)) + os.sep
    used = set()
    for album in store.all_albums():
        for link in album.get('files') or []:
            try:
                target = os.path.realpath(link) if os.path.islink(link) else ''
            except OSError:
                target = ''
            if target.startswith(root):
                used.add(target)
    return used


def _remove_torrent(qb, info_hash: str, cfg: dict) -> None:
    used = _linked_files(info_hash, cfg)
    try:
        qb.delete(info_hash, not used)
    except Exception as exc:
        logger.warning('removing %s from qBittorrent failed: %s', info_hash, exc)
    if not used:
        return _rmtree(folder(info_hash, cfg), cfg)
    # Other library entries use some of its files: only the rest go.
    for base, _, names in os.walk(folder(info_hash, cfg)):
        for name in names:
            path = os.path.join(base, name)
            if os.path.realpath(path) not in used:
                _remove_file(path, {'path': cfg['path']})
    logger.info('%s: %d of its files are kept, other library entries use them', info_hash, len(used))


def _rmtree(path: str, cfg: dict) -> None:
    """Only ever inside the download folder."""
    root = os.path.realpath(cfg['path'])
    real = os.path.realpath(path)
    if cfg['path'] and real != root and real.startswith(root + os.sep) and os.path.isdir(real):
        shutil.rmtree(real, ignore_errors=True)


def sweep_seeding() -> None:
    """Torrents qBittorrent stopped at their seeding limit: out of qBittorrent, files kept (the library's)."""
    cfg = qbit.settings()
    if not can_download():
        return
    downloading = {d['hash'] for d in store.downloads() if d.get('hash')}
    try:
        qb = qbit.client(cfg)
        for t in qb.torrents(cfg['category']):
            if t['hash'] not in downloading and t.get('state') in ('pausedUP', 'stoppedUP'):
                qb.delete(t['hash'], False)
                logger.info('%s: seeding limit reached, removed from qBittorrent (files kept)', t.get('name', t['hash']))
    except Exception as exc:
        logger.debug('seeding sweep: %s', exc)


def forget(job: str) -> None:
    """An album removed from the library: its torrent and its downloaded files go too."""
    h, cfg = job_hash(job), qbit.settings()
    if not h:
        return
    try:
        _remove_torrent(qbit.client(cfg), h, cfg)
    except Exception as exc:
        logger.warning('removing %s failed: %s', job, exc)
        if not _linked_files(h, cfg):
            _rmtree(folder(h, cfg), cfg)
