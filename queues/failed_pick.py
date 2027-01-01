"""Tells the user why a release they picked by hand didn't work out.

A failed pick goes back to Wanted, and from there to Unreleased when the movie has no
release date yet, which looked as if the pick was never tried. The reason is now in
the item's state history and in a notification.
"""
import logging
from typing import Any, Dict, Optional

from database.state_history import current_reason

_reported = set()  # scraper_grabs ids already notified about

_WORDS = {
    'ffprobe playability check failed': 'the file could not be played',
    'failed in cli_mount': 'the mount could not download it',
    'ghost job in cli_mount': 'the download disappeared from the mount',
    'health check broken': 'the file is broken or much smaller than advertised',
}


def _last_pick(item_id) -> Optional[Dict[str, Any]]:
    """The item's latest grab when it was made by hand and didn't reach the library."""
    from database.core import get_db_connection
    try:
        conn = get_db_connection()
        try:
            row = conn.execute(
                "SELECT trigger, outcome, outcome_reason, release_title, id FROM scraper_grabs "
                "WHERE item_id = ? ORDER BY id DESC LIMIT 1", (item_id,)).fetchone()
        finally:
            conn.close()
    except Exception as e:
        logging.debug(f"Could not read the last grab of item {item_id}: {e}")
        return None
    if not row or row[0] != 'manual' or row[1] not in ('pending', 'failed'):
        return None
    return {'outcome': row[1], 'reason': row[2] or '', 'release': row[3] or '', 'grab': row[4]}


def _text(pick: Dict[str, Any]) -> str:
    why = _WORDS.get(pick['reason'], pick['reason'])
    return 'the release you picked failed' + (f': {why}' if why else '')


def reason(item_id) -> Optional[str]:
    """'the release you picked failed: ...', or None when the last grab wasn't a failed pick."""
    pick = _last_pick(item_id)
    return _text(pick) if pick and pick['outcome'] == 'failed' else None


def report(item: Dict[str, Any], name: str) -> Optional[str]:
    """Call before an item leaves Adding or Checking for Wanted. Notifies the user
    when that ends a pick of theirs; returns the text for the state history."""
    item_id = item.get('id')
    pick = _last_pick(item_id)
    if not pick:
        return None
    if pick['outcome'] == 'pending':
        from database.scraper_grabs import mark_current_grab
        pick['reason'] = current_reason() or 'the download did not finish'
        mark_current_grab(item_id, 'failed', pick['reason'])
    text = _text(pick)
    if pick['grab'] in _reported:
        return text
    _reported.add(pick['grab'])
    try:
        from routes.notifications import store_notification
        store_notification(f'Picked release failed: {name}',
                           f"{text[0].upper()}{text[1:]}. Release: {pick['release']}", 'warning')
    except Exception as e:
        logging.debug(f"Could not store the failed pick notification: {e}")
    return text
