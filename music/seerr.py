"""Album requests from a Seerr that has music (SeerrNG): media type "music" with a MusicBrainz album id.

Used only for content sources with "music_requests" on. The source's normal runs pick up approved requests,
and the Seerr webhook makes it instant. Each request is taken once: an album removed later stays removed
until somebody requests it again.
"""

import logging
import threading

from music import catalog, store, worker
from utilities.settings import get_setting

logger = logging.getLogger(__name__)
APPROVED = ('MEDIA_APPROVED', 'MEDIA_AUTO_APPROVED')
_lock = threading.Lock()


def _on(value) -> bool:
    return value is True or str(value).strip().lower() in ('true', '1', 'yes', 'on')


def sources() -> dict:
    """{id: settings} of the enabled Seerr sources that take music requests."""
    return {k: v for k, v in (get_setting('Content Sources') or {}).items()
            if isinstance(v, dict) and k.startswith('Overseerr') and _on(v.get('enabled')) and _on(v.get('music_requests'))}


def take(source: str, request_id, mbid: str, requester: str) -> None:
    """Fetch a requested album, in the background (a source run must not wait for MusicBrainz)."""
    mbid = str(mbid or '').strip().lower()
    if not catalog.MBID.match(mbid):
        logger.warning('%s: music request %s has no MusicBrainz album id', source, request_id)
        return
    if worker.enabled() and not store.request_seen(source, request_id):
        threading.Thread(target=_take, args=(source, request_id, mbid, requester), daemon=True, name='music-seerr').start()


def _take(source: str, request_id, mbid: str, requester: str) -> None:
    with _lock:  # the webhook and a source run can bring the same request; MusicBrainz wants one at a time anyway
        if store.request_seen(source, request_id):
            return
        why = worker.unavailable()
        if why:
            logger.info('%s: music request %s waits: %s', source, request_id, why)
            return
        try:
            info = catalog.details(mbid)
            worker.adopt(mbid, info)
        except Exception as exc:  # tried again on the next run
            logger.warning('%s: album %s could not be looked up (%s)', source, mbid, type(exc).__name__)
            return
        mine = store.get(mbid)
        if not mine:
            store.add(mbid, **{k: info[k] for k in ('artist', 'title', 'year', 'kind', 'cover')})
        elif mine['only'] or mine['state'] == store.FAILED:  # some songs of it are here: now the whole album
            if mine['state'] in (store.WANTED, store.WORKING):
                return
            store.update(mbid, only=[], before=mine['only'], state=store.WANTED, error='', tried=[])
        store.mark_request(source, request_id)
        logger.info('%s: %s requested %s - %s', source, requester or 'someone', info['artist'], info['title'])
        worker.start(mbid)


def webhook(data: dict) -> None:
    """A Seerr notification about music. Only an approval counts."""
    from content_checkers.overseerr import _source_allows_requester
    if data.get('notification_type') not in APPROVED:
        return
    media, req = data.get('media') or {}, data.get('request') or {}
    requester = req.get('requestedBy_username') or ''
    allowed = [k for k, v in sources().items() if _source_allows_requester(v.get('allowed_requesters') or ['__all__'], requester)]
    # With several Seerr servers the webhook does not say which one sent it: their own runs take the request then.
    if len(allowed) == 1 and req.get('request_id'):
        take(allowed[0], req['request_id'], media.get('mbId') or media.get('externalId'), requester)
