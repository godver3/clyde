"""
NZB repair: find the items whose usenet file the mount reports broken and send
them back to Wanted (utilities.repair.send_broken_to_wanted).

  1. Read the mount's broken list (/api/repair/health or the built-in engine).
  2. Match each broken file to the row that plays it: the exact id the engine
     reports, the job id, then (only when the id isn't authoritative) the name.
  3. Skip what isn't proof: junk sources, and plain health-check marks on a
     file that still reads.
  4. Block the NZB and send the rows back to Wanted. The old file stays in the
     library until the normal pipeline collects a replacement; post-processing
     then removes it and its dead media-server version.

Broken entries no live row plays are removed from the mount when nothing else
uses their job. Releases already sent back are skipped until their
replacement's cleanup removes them.
"""

import logging
import os
import re
import sys
import time
from time import time as wall_time
from typing import NamedTuple, Optional

import requests

from database.core import get_db_connection
from utilities.settings import get_setting
from utilities.repair import (
    REPAIRABLE_STATES, activity_id, added_by_clyde, log_once, only_clydes, protocol_of, rows_waiting_on,
    note_waiting_given_up,
    send_broken_to_wanted,
)

logger = logging.getLogger(__name__)

# Module-level lock — prevents concurrent repair runs (manual UI + automated check)
import threading as _threading
_repair_lock = _threading.Lock()



# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _plex_cfg():
    url = get_setting('Plex', 'url', '').rstrip('/')
    token = get_setting('Plex', 'token', '')
    disabled = get_setting('Plex', 'disable_plex_library_checks', False)
    return url, token, disabled


def _client():
    """Active usenet client (climount or nzbdav) via the provider factory."""
    from usenet import get_usenet_client
    return get_usenet_client()


def _find_db_item_by_id(item_id):
    if not item_id:
        return None
    conn = get_db_connection()
    try:
        row = conn.execute('SELECT * FROM media_items WHERE id=?', (int(item_id),)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


# Reasons the mount gives with the exact file and the id of the row that plays it.
_EXACT_REASONS = {
    'usenet_segment_missing', 'media_probe_failed', 'media_no_playable_stream',
    'usenet_manifest_missing', 'usenet_manifest_invalid',
}


def _exact_target(entry, info_hash=''):
    """The mount's exact identity for a broken file (entry, file, job, row id),
    or None when the report doesn't name all of them."""
    reason = entry.get('failure_reason') or entry.get('reason') or ''
    if reason not in _EXACT_REASONS:
        return None
    target = {
        'entry_name': _entry_name(entry),
        'file_name': entry.get('file_name') or '',
        'info_hash': entry.get('info_hash') or entry.get('hash') or info_hash or '',
        'cli_debrid_id': entry.get('cli_debrid_id'),
        'reason': reason,
    }
    if not all((target['entry_name'], target['file_name'], target['info_hash'], target['cli_debrid_id'])):
        return None
    return target


def acknowledge_stale_target(target) -> bool:
    """Clear the mount's broken-health record for one exact file nothing plays
    any more. Deleting the job alone leaves the record (it is keyed by entry
    name), so every sweep would report it again."""
    payload = {
        'entry_name': target['entry_name'], 'file_name': target['file_name'],
        'info_hash': target['info_hash'], 'cli_debrid_id': int(target['cli_debrid_id']),
        'reason': target.get('reason') or '', 'status': 'pending',
    }
    try:
        code, body, error = _client().post_repair_replacement('ack', payload, timeout=20)
    except Exception as exc:
        code, body, error = 0, {}, str(exc)
    if code == 200 and (body or {}).get('status') in ('removed', 'already_removed'):
        return True
    logger.info(
        '[NZBRepair] Broken-record clear not accepted uuid=%s file=%s code=%s http=%s error=%s',
        target.get('info_hash') or '', target.get('file_name') or '',
        (body or {}).get('code') or '', code, error or '',
    )
    return False


# ---------------------------------------------------------------------------
# Provider health API
# ---------------------------------------------------------------------------

def _entry_name(entry: dict) -> str:
    return entry.get('entry_name') or entry.get('name') or entry.get('title') or ''


def fetch_broken_items(annotate_mount: bool = False) -> list:
    """Return list of broken entry dicts from the active usenet provider.
    If annotate_mount=True, adds 'mount_status' to each entry:
      'missing'  — file not found on mount
      'readable' — file exists and passed read test (likely false positive)
      'unreadable' — file exists but read test timed out or failed
      'unknown'  — no location_on_disk in DB, can't verify

    When debrid file naming is enabled, debrid torrent entries (protocol='torrent')
    are excluded — their rename causes false 'broken' status in cli_mount's health
    checks because the download link resolution uses the renamed name which RD
    doesn't recognise.
    """
    try:
        items = _client().fetch_broken_items()
    except Exception as e:
        logger.error(f'[NZBRepair] fetch_broken_items error: {e}')
        return []

    # cli_mount's /api/repair/health is protocol-agnostic (nzb + torrent
    # entries together); this function is the usenet-only view, so torrent
    # entries always need excluding here regardless of any other setting —
    # debrid_repair_engine.fetch_broken_items() is the symmetric torrent-only
    # counterpart. This used to only filter when enable_debrid_naming was on,
    # which left torrent entries (and their broken files, since climount_client
    # flattens one row per broken file) leaking into the Usenet tab whenever
    # that unrelated setting was off.
    before = len(items)
    items = [e for e in items if (e.get('protocol') or '').lower() != 'torrent']
    if len(items) < before:
        logger.info(f'[NZBRepair] Skipped {before - len(items)} debrid torrent entries')
    # Other apps' NZBs on the same mount are never Clyde's to repair.
    items = only_clydes(items)

    if not annotate_mount or not items:
        return items

    for entry in items:
        entry_name = _entry_name(entry)
        try:
            db_items = _find_db_items_by_entry_name(entry_name)
            if db_items is AMBIGUOUS:
                db_items = []
            loc = db_items[0].get('location_on_disk', '') if db_items else ''
            if not loc:
                entry['mount_status'] = 'unknown'
            else:
                import os as _os
                from utilities.settings import get_setting as _gs
                mount = _gs('Usenet Provider', 'mount_path', '/debrid').rstrip('/')
                file_path = mount + loc[len('/debrid'):] if loc.startswith('/debrid/') else loc
                if not _os.path.exists(file_path):
                    entry['mount_status'] = 'missing'
                elif _verify_file_readable(loc, timeout=8):
                    entry['mount_status'] = 'readable'
                else:
                    entry['mount_status'] = 'unreadable'
        except Exception:
            entry['mount_status'] = 'unknown'

    return items


def _health_check_active(entry):
    return bool(entry.get('active_run_id')) or entry.get('status') in ('checking', 'repairing')


def _scan_health_snapshot(client):
    """Clyde's entries on the mount, keyed by (protocol, name). Other apps' releases
    on the same debrid account or mount are never checked."""
    entries = client.list_repair_health(timeout=60, status='all')
    if entries is None:
        return None
    entries = only_clydes(entries)
    return {
        ((entry.get('protocol') or '').lower(), _entry_name(entry)): entry
        for entry in entries if _entry_name(entry)
    }


def _supports_single_entry_health(client):
    from usenet.base import UnsupportedFeaturesMixin

    get_entry = getattr(client, 'get_entry_health', None)
    if not callable(get_entry):
        return False
    return getattr(type(client), 'get_entry_health', None) is not UnsupportedFeaturesMixin.get_entry_health


def _alternate_protocols(candidates):
    """Order (checked_at, protocol, name) candidates oldest check first within each
    protocol, taking one from each protocol in turn. Sorting them all together put
    every never-checked usenet file ahead of every torrent ('nzb' < 'torrent'), so a
    big usenet backlog kept debrid files from being checked for weeks."""
    queues = {}
    for candidate in sorted(candidates):
        queues.setdefault(candidate[1], []).append(candidate)
    lists = [queues[protocol] for protocol in sorted(queues)]
    for i in range(max((len(items) for items in lists), default=0)):
        for items in lists:
            if i < len(items):
                yield items[i]


class _PendingHealthCheck(NamedTuple):
    client: object
    protocol: str
    name: str
    previous_check: Optional[str]
    retry_after: Optional[float]
    job_id: str = ''


class RollingRepairScan:
    """Re-check one mount entry at a time across both protocols.

    It only checks: the mount marks a failed file broken, and the established repair
    paths pick it up (the NZB broken-list watcher, the debrid repair cycle). Each
    source is (client, on_broken); on_broken(entry) is an optional notification.
    """

    FALLBACK_SNAPSHOT_INTERVAL = 30
    window_end = None
    window_active = None

    def __init__(self):
        self._pending = None
        self._pending_run_id = None
        self._last_fallback_snapshot = {}
        self._history_window_start = None
        self._history_window_end = None
        self._run_id = None
        self._history_remaining = None
        self._history_watch = None
        self._history_finalized = False

    @staticmethod
    def _write_history(operation, *args):
        try:
            return operation(*args)
        except Exception:
            logger.exception('[RepairScan] Could not save scan history')

    def _finish_check(self, repairs, listings, window_open):
        from database.repair_scan import record_repair_scan_check, record_repair_scan_result

        check = self._pending
        entry = None
        need_fallback = not _supports_single_entry_health(check.client)
        if not need_fallback:
            entry = (check.client.get_entry_health(check.name, job_id=check.job_id)
                     if check.job_id else check.client.get_entry_health(check.name))
            if isinstance(entry, dict):
                if not window_open():
                    return False
                current = listings.get(check.client)
                if isinstance(current, dict):
                    if check.protocol:
                        current.pop(('', check.name), None)
                    current[(check.protocol, check.name)] = entry
            elif entry is None:
                if getattr(check.client, 'last_health_status', None) == 404:
                    if not window_open():
                        return False
                    current = listings.get(check.client)
                    if isinstance(current, dict):
                        current.pop((check.protocol, check.name), None)
                        current.pop(('', check.name), None)
                else:
                    need_fallback = True
            else:
                entry = None
                need_fallback = True

        if need_fallback:
            now = time.monotonic()
            last = self._last_fallback_snapshot.get(check.client)
            if last is not None and now - last < self.FALLBACK_SNAPSHOT_INTERVAL:
                return False
            self._last_fallback_snapshot[check.client] = now
            entries = _scan_health_snapshot(check.client)
            if entries is None or not window_open():
                return False
            listings[check.client] = entries
            entry = entries.get((check.protocol, check.name)) or entries.get(('', check.name))

        if entry is not None:
            if _health_check_active(entry):
                return False
            # cli_mount can return the old terminal status just after the POST.
            # Both adapters expose the provider's completion timestamp.
            checked = entry.get('last_checked_at')
            if not checked or checked == check.previous_check:
                # A dispatched request may have failed before the provider received it.
                if check.retry_after is not None and time.monotonic() >= check.retry_after:
                    self._pending = None
                    self._pending_run_id = None
                    logger.warning('[RepairScan] No fresh health result for %r', check.name)
                return False
            record_repair_scan_check(check.protocol, check.name, checked_at=wall_time())
            # A result may arrive on a later pass. Attribute it to the dispatch.
            if self._pending_run_id is not None:
                self._write_history(record_repair_scan_result, self._pending_run_id, check.protocol,
                                    entry.get('status') == 'broken')
                if self._pending_run_id == self._run_id and self._history_remaining is not None:
                    self._history_remaining.discard((check.protocol, check.name))
            on_broken = repairs.get(check.protocol)
            if entry.get('status') == 'broken' and on_broken:
                try:
                    on_broken(entry)
                except Exception as exc:
                    logger.warning('[RepairScan] Broken-file notification failed: %s', exc)
            logger.info('[RepairScan] %s: %s', check.name, entry.get('status') or 'unknown')
        self._pending = None
        self._pending_run_id = None
        return True

    def _wait_for_check(self, repairs, listings, window_open):
        from database.repair_scan import repair_scan_control_lock, repair_scan_blocked

        def can_finish():
            with repair_scan_control_lock:
                return window_open() or (
                    self.window_active is not None and self.window_active()
                    and repair_scan_blocked(self._history_window_start)
                )

        while self._pending and can_finish():
            if self._finish_check(repairs, listings, can_finish):
                return True
            if can_finish():
                time.sleep(3)
        return False

    @staticmethod
    def _stop_status(window_end):
        if window_end is None or time.time() >= window_end:
            return 'window_closed', 'The repair window closed.'
        return 'stopped', 'The rolling repair scan was stopped.'

    def _close_history(self, status, message):
        from database.repair_scan import finish_repair_scan_run

        if self._run_id is None or self._history_finalized:
            return
        self._history_finalized = True
        if self._history_watch is not None:
            self._history_watch.set()
        self._write_history(finish_repair_scan_run, self._run_id, status, message)

    def _watch_history_until_close(self, window_open):
        from database.repair_scan import finish_repair_scan_run, repair_scan_blocked, repair_scan_control_lock

        run_id, window_start, window_end = self._run_id, self._history_window_start, self._history_window_end
        if (run_id is None or window_end is None or self._history_finalized
                or self._history_watch is not None):
            return
        cancelled = self._history_watch = _threading.Event()

        def watch():
            # The dispatcher skips closed windows. This watcher only closes the
            # history row and never dispatches a check or repair.
            while not cancelled.is_set():
                with repair_scan_control_lock:
                    if time.time() >= window_end or not (window_open() or repair_scan_blocked(window_start)):
                        if not cancelled.is_set():
                            self._write_history(finish_repair_scan_run, run_id, *self._stop_status(window_end))
                        return
                delay = max(0, min(5, window_end - time.time()))
                if cancelled.wait(delay):
                    return

        _threading.Thread(target=watch, name='repair-scan-history', daemon=True).start()

    def run(self, sources, window_open, *, window_start, between_checks=None):
        """Check the entries that still need a check in this window.

        between_checks() runs after each finished check (e.g. to start a repair cycle).
        """
        from database.repair_scan import repair_scan_blocked, repair_scan_control_lock

        if self._history_window_start != window_start:
            self._close_history(*self._stop_status(self._history_window_end))
            self._history_window_start = window_start
            self._history_window_end = self.window_end
            self._last_fallback_snapshot = {}
            self._run_id = None
            self._history_remaining = None
            self._history_watch = None
            self._history_finalized = False

        try:
            complete = self._run(sources, window_open, window_start, between_checks)
        except Exception:
            with repair_scan_control_lock:
                if repair_scan_blocked(window_start):
                    self._watch_history_until_close(window_open)
                else:
                    self._close_history('error', 'The scan encountered an error.')
            raise

        with repair_scan_control_lock:
            if complete:
                # Also when paused/skipped during the last in-flight check: every file got checked.
                self._close_history('finished', 'All listed entries checked for this window.')
                return True
            if repair_scan_blocked(window_start):
                self._watch_history_until_close(window_open)
                return False
            if not window_open():
                self._close_history(*self._stop_status(self._history_window_end))
            else:
                self._watch_history_until_close(window_open)
        return complete

    def _run(self, sources, window_open, window_start, between_checks):
        from database.repair_scan import (
            get_active_repair_scan_run, load_repair_scan_checks, repair_scan_control_lock,
            start_repair_scan_run,
        )

        if self._run_id is None and window_open():
            self._run_id = self._write_history(get_active_repair_scan_run, window_start)
        repairs = {protocol: repair for protocol, (_, repair) in sources.items()}
        listings = {}
        self._wait_for_check(repairs, listings, window_open)
        candidates = []
        library_total = 0
        complete = True
        checks_by_protocol = {}
        unclassified = {}
        for protocol, (client, _) in sources.items():
            if not window_open():
                return False
            if client not in listings:
                listings[client] = _scan_health_snapshot(client)
            entries = listings[client]
            if entries is None:
                complete = False
                continue
            # cli_mount clears the protocol during a probe and can leave it blank after a restart.
            names = {name for kind, name in entries if kind in ('', protocol)}
            checks = load_repair_scan_checks(protocol, names)
            checks_by_protocol[protocol] = checks
            if any(entry.get('status') == 'checking'
                   or (entry.get('active_run_id') or '').startswith('recheck-')
                   for entry in entries.values()):
                # A single-entry probe can survive a Clyde restart.
                if not getattr(self, '_busy_logged', False):
                    logger.info('[RepairScan] Mount is already checking a file; waiting for it to finish')
                    self._busy_logged = True
                return False
            self._busy_logged = False
            for kind, name in entries:
                if kind == '':
                    # Keep the first source unless another one already checked this entry.
                    owner = unclassified.get(name)
                    if owner is None or (name in checks and name not in checks_by_protocol[owner]):
                        unclassified[name] = protocol

        for protocol, checks in checks_by_protocol.items():
            client = sources[protocol][0]
            for kind, name in listings[client]:
                if kind == protocol or (kind == '' and unclassified[name] == protocol):
                    library_total += 1
                    checked_at = checks.get(name, float('-inf'))
                    if checked_at < window_start:
                        candidates.append((checked_at, protocol, name))

        total = len(candidates)
        if total:
            logger.info('[RepairScan] Starting: %d file(s) to check in this window', total)
        done = 0

        def closed():
            logger.info('[RepairScan] Dispatch stopped after %d check(s); %d remaining',
                        done, total - done)
            return False

        for _, protocol, name in _alternate_protocols(candidates):
            if not window_open():
                return closed()
            client = sources[protocol][0]
            entries = listings.get(client)
            if entries is None:
                complete = False
                continue
            entry = entries.get((protocol, name))
            if entry is None and unclassified.get(name) == protocol:
                entry = entries.get(('', name))
            if not entry:
                continue
            if _health_check_active(entry):
                complete = False
                continue
            with repair_scan_control_lock:
                if not window_open():
                    return closed()
                if self._history_remaining is None:
                    active_run = self._run_id or self._write_history(get_active_repair_scan_run, window_start)
                    self._run_id = self._write_history(
                        start_repair_scan_run, library_total, total, window_start, active_run,
                    )
                    self._history_remaining = {(kind, entry_name) for _, kind, entry_name in candidates}
            logger.info('[RepairScan] Checking %s (%d/%d)', name, done + 1, total)
            status = (client.recheck_entry_health(name, timeout=30, job_id=entry['job_id'])
                      if entry.get('job_id') else client.recheck_entry_health(name, timeout=30))
            if status is not None and status < 500 and not 200 <= status < 300:
                logger.warning('[RepairScan] Recheck failed for %r (HTTP %s)', name, status)
                complete = False
                continue
            # A failed transport can still leave a probe running on the mount.
            # Give up on a probe after 60s if the request failed, or 10 min if the mount
            # accepted it but never reported a result (e.g. it restarted mid-check).
            retry_after = time.monotonic() + (60 if status is None or status >= 500 else 600)
            self._pending = _PendingHealthCheck(
                client, protocol, name, entry.get('last_checked_at'), retry_after,
                entry.get('job_id') or '',
            )
            self._pending_run_id = (
                self._run_id if (protocol, name) in self._history_remaining else None
            )
            if not self._wait_for_check(repairs, listings, window_open):
                complete = False
                if not window_open():
                    return closed()
            else:
                done += 1
                if between_checks is not None:
                    between_checks()
        if total:
            logger.info('[RepairScan] Pass finished: %d of %d checked%s', done, total,
                        '' if complete else ' (some will be retried)')
        return complete


class _CheckPass(RollingRepairScan):
    """RollingRepairScan outside the repair window (Run Health Scan, the repair
    task): same one-at-a-time checks of Clyde's entries, no nightly history."""

    @staticmethod
    def _write_history(operation, *args):
        return None


# Partial passes skip entries Clyde checked this recently (the engine's own
# "stale" age for its health runs).
CHECK_PASS_STALE_SECONDS = 7 * 86400
_check_pass_lock = _threading.Lock()
_check_pass = {'thread': None, 'stop': None, 'full': False, 'pending': {}}

# Which repair engine a check-pass source's broken files go to.
_PROTOCOLS = ('nzb', 'torrent')


def _check_pass_sources(protocols=None):
    from usenet import debrid_repair_engine
    from usenet.base import REPAIR_API, supports
    sources = {}
    for protocol, get_client in (('nzb', _client), ('torrent', debrid_repair_engine._client)):
        if protocols is not None and protocol not in protocols:
            continue
        try:
            client = get_client()
        except Exception as exc:
            logger.debug('[RepairScan] No %s client: %s', protocol, exc)
            continue
        if client is not None and supports(client, REPAIR_API) and client.is_enabled():
            sources[protocol] = (client, None)
    return sources


def run_check_pass(full: bool = False, should_continue=lambda: True, protocols=None) -> bool:
    """Check Clyde's own mount entries one at a time (never other apps').
    full: every entry; otherwise those Clyde hasn't checked in a week.
    protocols: 'nzb' and/or 'torrent' (default both).
    Returns True when every candidate was checked."""
    sources = _check_pass_sources(protocols)
    if not sources:
        logger.info('[RepairScan] No mount with health checks is set up')
        return False
    cutoff = wall_time() if full else wall_time() - CHECK_PASS_STALE_SECONDS
    logger.info('[RepairScan] %s check of Clyde\'s %s files started', 'Full' if full else 'Partial',
                ' and '.join('usenet' if p == 'nzb' else 'debrid' for p in sources))
    return _CheckPass().run(sources, should_continue, window_start=cutoff)


def start_check_pass(full: bool = False, triggered_by: str = 'manual', protocols=None,
                     queue: bool = False) -> bool:
    """run_check_pass in the background, then repair what turned up broken
    (only the protocols checked). False when a pass is already running, unless
    queue: then this pass runs right after it (the monthly usenet check must not
    be lost to a debrid pass that happens to be running)."""
    protocols = tuple(p for p in (protocols or _PROTOCOLS) if p in _PROTOCOLS)
    with _check_pass_lock:
        if check_pass_running():
            if not queue:
                return False
            pending = _check_pass['pending']
            for p in protocols:
                pending[p] = (pending.get(p, (False, triggered_by))[0] or full, triggered_by)
            logger.info('[RepairScan] A check is running; %s check queued after it',
                        '/'.join('usenet' if p == 'nzb' else 'debrid' for p in protocols))
            return True
        stop = _threading.Event()

        def work(protocols, full, triggered_by):
            try:
                while True:
                    run_check_pass(full, lambda: not stop.is_set(), protocols=protocols)
                    if stop.is_set():
                        return
                    from usenet import debrid_repair_engine
                    engines = {'nzb': sys.modules[__name__], 'torrent': debrid_repair_engine}
                    for protocol in protocols:
                        try:
                            logger.info('[RepairScan] After the check: %s',
                                        engines[protocol].run_repair(triggered_by=triggered_by))
                        except Exception as exc:
                            logger.error('[RepairScan] Repair after the check failed: %s', exc, exc_info=True)
                    with _check_pass_lock:
                        pending = _check_pass['pending']
                        if not pending:
                            # Under the lock: a pass asked for from now on starts its own thread
                            _check_pass['thread'] = None
                            return
                        protocols = tuple(p for p in _PROTOCOLS if p in pending)
                        full = any(pending[p][0] for p in protocols)
                        triggered_by = pending[protocols[0]][1]
                        pending.clear()
                        _check_pass['full'] = full
            except Exception:
                logger.exception('[RepairScan] Check pass failed')
            finally:
                with _check_pass_lock:
                    if _check_pass['thread'] is _threading.current_thread():
                        _check_pass['thread'] = None
                        _check_pass['pending'] = {}

        thread = _threading.Thread(target=work, args=(protocols, full, triggered_by),
                                   name='repair-check-pass', daemon=True)
        _check_pass.update(thread=thread, stop=stop, full=full, pending={})
        thread.start()
        return True


def check_pass_running() -> bool:
    thread = _check_pass.get('thread')
    return bool(thread and thread.is_alive())


def stop_check_pass() -> bool:
    stop = _check_pass.get('stop')
    if stop is None or not check_pass_running():
        return False
    stop.set()
    return True

_listing_cache = {}
_listing_lock = _threading.Lock()
_listing_fetch_lock = _threading.Lock()  # Home and Repair Manager asking at once share one fetch
LISTING_CACHE_SECONDS = 20


def health_listing(client):
    """Every health entry on a mount (status='all'), shared for up to 20 s by the
    usenet and debrid counts: on a 11k-job mount one listing takes ~2 s. The rolling
    scan and repairs read their own fresh lists."""
    key = (type(client).__name__, getattr(client, 'base_url', None))

    def cached():
        with _listing_lock:
            hit = _listing_cache.get(key)
        return hit[1] if hit and time.monotonic() - hit[0] < LISTING_CACHE_SECONDS else None

    entries = cached()
    if entries is not None:
        return entries
    with _listing_fetch_lock:
        entries = cached()
        if entries is None:
            entries = client.list_repair_health(timeout=60, status='all')
            if entries is not None:
                with _listing_lock:
                    _listing_cache[key] = (time.monotonic(), entries)
    return entries


def get_health_summary():
    """Health-state counts for Clyde's usenet entries (unchecked ones as unknown);
    None when the mount didn't answer.
    Other apps' NZBs on the same mount aren't counted."""
    try:
        entries = health_listing(_client())
        if entries is None:
            return None
        counts: dict = {}
        for e in only_clydes(entries):
            if (e.get('protocol') or '').lower() == 'torrent':
                continue
            st = (e.get('status') or 'unknown').lower()
            counts[st] = counts.get(st, 0) + 1
        return counts
    except Exception as e:
        logger.debug(f'[NZBRepair] get_health_summary error: {e}')
        return None


# ---------------------------------------------------------------------------
# DB lookup
# ---------------------------------------------------------------------------

def _resolve_info_hash_from_provider(entry_name: str) -> str:
    """Resolve job UUID from provider by entry name. Returns '' if not found."""
    if not entry_name:
        return ''
    try:
        return _client().resolve_job_id(entry_name)
    except Exception as e:
        logger.debug(f'[NZBRepair] resolve_job_id error: {e}')
        return ''

def _count_live_items_for_hash(info_hash: str) -> int:
    """How many live media_items rows use nzb:{info_hash}. -1 when the lookup fails."""
    if not info_hash:
        return 0
    conn = get_db_connection()
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM media_items WHERE filled_by_torrent_id = ? "
            "AND state IN ('Collected','Checking','Upgrading','Adding')",
            (f'nzb:{info_hash}',),
        ).fetchone()[0]
    except Exception as e:
        logger.debug(f'[NZBRepair] live-row count error for {info_hash}: {e}')
        return -1
    finally:
        conn.close()


# (job, file) pairs already logged as unused this run of the app, so a mount that
# won't clear the record (cli_mount refuses some reasons) doesn't log every sweep.
_unused_reported = set()


def _same_file(stored: str, file_name: str) -> bool:
    """filled_by_file vs the provider's broken file name (basename, no case)."""
    if not stored or not file_name:
        return False
    return os.path.basename(stored).strip().lower() == os.path.basename(file_name).strip().lower()


def _row_plays_file(row: dict, file_name: str) -> bool:
    """The row plays this file under any name it is known by: the recorded
    file, the symlink source, the original name, the library path itself
    (Direct Mount) or where its symlink really points. filled_by_file alone is
    not enough: a few rows record '- 01.mkv' but link to '- 02.mkv', or keep an
    obfuscated name, and calling such a file unused would hide what plays."""
    names = [row.get('filled_by_file'), row.get('original_path_for_symlink'),
             row.get('original_filename'), row.get('location_on_disk')]
    loc = row.get('location_on_disk')
    if loc:
        try:
            if os.path.islink(loc):
                names.append(os.readlink(loc))
        except OSError:
            pass
    return any(_same_file(n, file_name) for n in names)


def _resolve_broken_file(entry: dict, info_hash: str):
    """Pin a per-file broken report to the live row that plays that file.

    Returns ('item', row) when exactly one live row of this job plays the
    broken file, ('unused', rows) when every live row of this job has its file
    recorded and none of them is the broken one (a leftover of a pack whose
    episode was already replaced), or None when it can't tell (no file name,
    no live rows, a row without filled_by_file, several rows on one file):
    callers then keep the job-level behaviour.
    """
    file_name = (entry.get('file_name') or '').strip()
    if not file_name or not info_hash:
        return None
    conn = get_db_connection()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM media_items WHERE filled_by_torrent_id = ? "
            "AND state IN ('Collected','Checking','Upgrading','Adding')",
            (f'nzb:{info_hash}',),
        ).fetchall()]
    except Exception as e:
        logger.debug(f'[NZBRepair] broken-file lookup error for {info_hash}: {e}')
        return None
    finally:
        conn.close()
    if not rows:
        return None
    owners = [r for r in rows if _row_plays_file(r, file_name)]
    cli_id = entry.get('cli_debrid_id')
    if cli_id:
        exact = [r for r in owners if str(r.get('id')) == str(cli_id)]
        if len(exact) == 1:
            return ('item', exact[0])
    if len(owners) == 1:
        return ('item', owners[0])
    if not owners and all((r.get('filled_by_file') or '').strip() for r in rows):
        return ('unused', rows)
    return None


def _clear_unused_broken_file(entry: dict, entry_name: str, info_hash: str, rows: list) -> bool:
    """Ask the mount to hide one broken file no live item plays; the job and
    its other files stay. The id only guards against a changed registration:
    the file's own registration when it has one, else a live row of the job."""
    target = {
        'entry_name': entry_name,
        'file_name': entry.get('file_name') or '',
        'info_hash': info_hash,
        'cli_debrid_id': entry.get('cli_debrid_id') or rows[0].get('id'),
        'reason': entry.get('failure_reason') or entry.get('reason') or '',
    }
    try:
        return bool(acknowledge_stale_target(target))
    except Exception as e:
        logger.debug(f'[NZBRepair] unused-file ack error for {entry_name!r}: {e}')
        return False


def _find_db_item_by_info_hash(info_hash: str) -> Optional[dict]:
    """
    Look up a media_items row whose filled_by_torrent_id == 'nzb:{info_hash}'.

    Returns None (rather than an arbitrary row) if MORE THAN ONE live row shares
    this exact torrent id — e.g. two different versions (1080p/4k) that ended up
    sharing a job id due to a since-fixed dedup bug. Acting on an arbitrary one of
    them (repairing/resetting/deleting) can destroy the other version's file.
    Callers fall back to _find_db_items_by_entry_name, which returns the full set
    for the caller to handle explicitly.
    """
    if not info_hash:
        return None
    conn = get_db_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM media_items WHERE filled_by_torrent_id = ? "
            "AND state IN ('Collected','Checking','Upgrading','Adding')",
            (f'nzb:{info_hash}',),
        ).fetchall()
        if len(rows) > 1:
            logger.warning(
                f'[NZBRepair] {len(rows)} live items share torrent id nzb:{info_hash} '
                f'(likely different versions) — refusing to pick one arbitrarily'
            )
            return None
        return dict(rows[0]) if rows else None
    except Exception as e:
        logger.debug(f'[NZBRepair] DB lookup error for {info_hash}: {e}')
        return None
    finally:
        conn.close()


# Sentinel returned by _find_db_items_by_entry_name when a fuzzy strategy matched
# multiple rows that could not be disambiguated. Callers MUST check for this
# explicitly and treat it as "skip this entry" — NOT as "no DB item / orphan".
# Falling through to orphan-delete logic on this result would delete a cli_mount
# entry that a live (but unidentified) row still depends on.
AMBIGUOUS = object()


def _disambiguate_by_version_in_name(rows: list, entry_name: str):
    """
    When a fuzzy match strategy (imdb_id-only, or title+S/E-only) returns multiple
    rows, try to narrow to the one whose version appears in entry_name as a
    " - <version> - " delimited segment (the structured NZB naming convention
    used by _build_nzb_title in routes/scraper_routes.py, when 'Enable NZB File
    Naming' and 'Include Version' are both on — the version is sanitized the
    same way filenames are, stripping \\/*?:"<>| and trailing '*').

    This is inherently best-effort: if naming is off, or the version isn't
    embedded for any other reason, no segment will match and this correctly
    falls through to AMBIGUOUS rather than a false match. If more than one row's
    sanitized version matches (or none do), return the AMBIGUOUS sentinel rather
    than an empty list or a guess — an empty list would be mistaken for "no
    match" and trigger orphan-delete logic, destroying a file another live
    version still needs.
    """
    if len(rows) <= 1:
        return rows
    _name_lower = entry_name.lower()
    _matched = []
    for r in rows:
        _ver = (r.get('version') or '').rstrip('*')
        if not _ver:
            continue
        _ver_san = re.sub(r'[\\/*?:"<>|]', '', _ver).strip().lower()
        if _ver_san and f' - {_ver_san} - ' in _name_lower:
            _matched.append(r)
    if len(_matched) == 1:
        return _matched
    logger.warning(
        f'[NZBRepair] {len(rows)} live items ambiguously match entry {entry_name!r} '
        f'(likely different versions) — refusing to pick one arbitrarily'
    )
    return AMBIGUOUS


def _find_db_items_by_entry_name(entry_name: str):
    """
    Find ALL DB items whose files belong to this provider entry (folder).
    Falls through multiple strategies from most to least precise.
    Only used when hash-based lookup fails.

    Handles three scenarios:
    - Original entry: debrid_folder_name matches entry_name exactly
    - Replacement entry: filled_by_file matches entry_name (after repair, debrid_folder_name
      still has old name but filled_by_file was updated to the new replacement name)
    - Partial match: IMDB ID + episode extracted from entry_name pattern

    Returns a list (possibly empty = genuinely not found), OR the AMBIGUOUS
    sentinel if a fuzzy strategy matched multiple rows it couldn't tell apart
    (e.g. two versions of the same movie/episode). Callers MUST check for
    AMBIGUOUS explicitly and skip the entry — treating it as an empty list
    would trigger orphan-delete logic and destroy a file a live row still needs.
    """
    if not entry_name:
        return []
    conn = get_db_connection()
    _LIVE = "('Collected','Checking','Upgrading')"
    try:
        # Strategy 1: Exact debrid_folder_name match
        rows = conn.execute(
            f"SELECT * FROM media_items WHERE debrid_folder_name = ? AND state IN {_LIVE}",
            (entry_name,),
        ).fetchall()
        if rows:
            return [dict(r) for r in rows]

        # Strategy 2: filled_by_file without extension equals entry_name
        # Handles replacement NZBs where filled_by_file was updated but debrid_folder_name wasn't
        rows = conn.execute(
            f"""SELECT * FROM media_items
               WHERE REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(
                   filled_by_file,'.mkv',''),'.mp4',''),'.avi',''),'.m4v',''),'.ts','') = ?
               AND state IN {_LIVE}""",
            (entry_name,),
        ).fetchall()
        if rows:
            return [dict(r) for r in rows]

        # Strategy 3: location_on_disk path contains entry_name as directory component
        rows = conn.execute(
            f"SELECT * FROM media_items WHERE location_on_disk LIKE ? AND state IN {_LIVE}",
            (f'%/{entry_name}/%',),
        ).fetchall()
        if rows:
            return [dict(r) for r in rows]

        # Strategy 4: IMDB ID + episode number extracted from entry_name
        # Handles {imdb-ttXXX} pattern with S/E — works when names diverge between releases.
        # These match on imdb_id (+ S/E for episodes) only — if two versions (e.g.
        # 1080p/4k) are both live, this can return both rows. If more than one row
        # comes back and we can't disambiguate, refuse to guess: acting on the wrong
        # row can delete another live version's file.
        imdb_match = re.search(r'\{imdb-(tt\d+)\}', entry_name)
        ep_match = re.search(r'[Ss](\d{1,2})[Ee](\d{1,2})', entry_name)
        if imdb_match and ep_match:
            imdb_id = imdb_match.group(1)
            season_num = int(ep_match.group(1))
            ep_num = int(ep_match.group(2))
            rows = conn.execute(
                f"""SELECT * FROM media_items
                   WHERE imdb_id = ? AND season_number = ? AND episode_number = ?
                   AND state IN {_LIVE}""",
                (imdb_id, season_num, ep_num),
            ).fetchall()
            if rows:
                return _disambiguate_by_version_in_name([dict(r) for r in rows], entry_name)
        elif imdb_match and not ep_match:
            # Movie: IMDB ID only
            imdb_id = imdb_match.group(1)
            rows = conn.execute(
                f"SELECT * FROM media_items WHERE imdb_id = ? AND type = 'movie' AND state IN {_LIVE}",
                (imdb_id,),
            ).fetchall()
            if rows:
                return _disambiguate_by_version_in_name([dict(r) for r in rows], entry_name)

        # Strategy 5: original_scraped_torrent_title match
        rows = conn.execute(
            f"SELECT * FROM media_items WHERE original_scraped_torrent_title = ? AND state IN {_LIVE}",
            (entry_name,),
        ).fetchall()
        if rows:
            return [dict(r) for r in rows]

        # Strategy 6: Episode SxxExx + title prefix (last resort for shows without IMDB tag)
        if ep_match and not imdb_match:
            season_num = int(ep_match.group(1))
            ep_num = int(ep_match.group(2))
            raw_title = entry_name[:ep_match.start()].replace('.', ' ').replace('_', ' ').strip()
            title_prefix = ' '.join(raw_title.split()[:3])
            if title_prefix:
                rows = conn.execute(
                    f"""SELECT * FROM media_items
                       WHERE title LIKE ? AND season_number = ? AND episode_number = ?
                       AND state IN {_LIVE}""",
                    (title_prefix + '%', season_num, ep_num),
                ).fetchall()
                if rows:
                    return _disambiguate_by_version_in_name([dict(r) for r in rows], entry_name)

        return []
    except Exception as e:
        logger.debug(f'[NZBRepair] DB entry lookup error for {entry_name!r}: {e}')
        return []
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# File readability verification (subprocess with hard timeout — safe on FUSE)
# ---------------------------------------------------------------------------

_HEADER_MEMO: dict = {}   # (path, size, mtime) -> (monotonic time, header dict or None)
_HEADER_MEMO_TTL = 30.0

# Subtitle tracks seen by the header read, kept longer than the memo so the
# subtitle downloader (post-processing, minutes later) reuses the add-time
# ffprobe instead of reading the file again. realpath -> (monotonic, tracks)
_SUB_TRACKS: dict = {}
_SUB_TRACKS_TTL = 6 * 3600.0


def cached_subtitle_tracks(file_path: str):
    """Subtitle tracks [{codec, language, forced}] from an earlier header
    read of this file, or None when it hasn't been probed recently."""
    import os as _os_s
    import time as _time_s
    try:
        key = _os_s.path.realpath(file_path)
    except Exception:
        key = file_path
    hit = _SUB_TRACKS.get(key) or _SUB_TRACKS.get(file_path)
    if hit and _time_s.monotonic() - hit[0] < _SUB_TRACKS_TTL:
        return hit[1]
    return None


def _media_header(file_path: str, timeout: int = 10):
    """Stream types and duration from ONE ffprobe header read, or None if it failed.

    The playability gate needs both (no-video check, then a read offset from the
    duration); asking ffprobe once for both saves a process and a header read on
    the mount per check. Memoised briefly per file so the two callers share it.
    """
    import json as _json_h
    import os as _os_h
    import subprocess as _sp
    import shutil as _sh
    import time as _time_h
    if not _sh.which('ffprobe'):
        return None
    try:
        st = _os_h.stat(file_path)
        key = (file_path, st.st_size, st.st_mtime)
    except OSError:
        key = (file_path, None, None)
    now = _time_h.monotonic()
    hit = _HEADER_MEMO.get(key)
    if hit and now - hit[0] < _HEADER_MEMO_TTL:
        return hit[1]
    info = None
    try:
        r = _sp.run(
            ['ffprobe', '-v', 'error',
             '-show_entries',
             'stream=codec_type,codec_name:stream_tags:stream_disposition=forced:format=duration',
             '-of', 'json', file_path],
            timeout=timeout, capture_output=True, text=True,
        )
        if r.returncode == 0:
            data = _json_h.loads(r.stdout or '{}')
            try:
                duration = float((data.get('format') or {}).get('duration'))
            except (TypeError, ValueError):
                duration = None
            streams = data.get('streams') or []
            info = {'types': [st.get('codec_type') for st in streams],
                    'duration': duration}
            from utilities.subtitle_lang import track_frames as _frames
            subs = [{'codec': (st.get('codec_name') or '').lower(),
                     'language': ((st.get('tags') or {}).get('language') or '').strip().lower(),
                     'forced': bool((st.get('disposition') or {}).get('forced')),
                     'title': (st.get('tags') or {}).get('title') or '',
                     'frames': _frames(st.get('tags'))}
                    for st in streams if st.get('codec_type') == 'subtitle']
            try:
                _real = _os_h.path.realpath(file_path)
            except Exception:
                _real = file_path
            if len(_SUB_TRACKS) > 2048:
                _SUB_TRACKS.clear()
            _SUB_TRACKS[_real] = (now, subs)
    except Exception:
        info = None
    if len(_HEADER_MEMO) > 256:
        _HEADER_MEMO.clear()
    _HEADER_MEMO[key] = (now, info)
    return info


def _media_duration_seconds(file_path: str, timeout: int = 10):
    """Best-effort media duration in seconds via ffprobe (reads header only).

    Returns a float, or None if ffprobe is unavailable / the duration can't be
    determined. Used to pick a read offset deeper into the file.
    """
    info = _media_header(file_path, timeout=timeout)
    return info.get('duration') if info else None


def _media_lacks_video(file_path: str, timeout: int = 10) -> bool:
    """True only when ffprobe parsed the header and found streams but no video.

    A file whose container parses yet holds no video stream (e.g. RAR volumes
    stitched in the wrong order, which Plex shows with no audio/video) still
    yields packets, so the packet read below would pass it. Any ffprobe error,
    timeout or missing binary returns False: that is not proof of anything.
    """
    info = _media_header(file_path, timeout=timeout)
    if not info:
        return False
    types = info.get('types') or []
    return bool(types) and 'video' not in types


def _probe_readable_once(file_path: str, offset_seconds=None, timeout: int = 10):
    """One readability probe of a file on the (possibly lazy/FUSE/debrid) mount.

    Returns:
      True  — confirmed readable (a real packet was decoded at the probe point,
              or the dd fallback read its block);
      False — confidently UNreadable (the tool ran and could not get the data);
      None  — INCONCLUSIVE (timeout / spawn error) — the mount may just be busy,
              so the caller must NOT treat this as 'dead'.

    Runs in a subprocess with a hard timeout so a hung FUSE read parks in the
    child (D-state), never the main process. Prefers ffprobe: it seeks to
    `offset_seconds` (deeper into the file when known) and pulls a real packet via
    -read_intervals. Reading DEEP matters on lazy mounts — the header/first block
    is often cached while the body is gone, so a start-only read can pass on a
    file whose content is actually dead. Falls back to a dd first-block read when
    ffprobe isn't installed.
    """
    import subprocess as _sp
    import shutil as _sh
    try:
        if _sh.which('ffprobe'):
            # Seek to the offset (if known) and read one packet from there;
            # otherwise read one packet from the start.
            interval = f'{offset_seconds:.0f}%+#1' if offset_seconds else '%+#1'
            r = _sp.run(
                ['ffprobe', '-v', 'error',
                 '-read_intervals', interval,
                 '-show_entries', 'packet=pos',
                 '-of', 'csv=p=0', file_path],
                timeout=timeout, capture_output=True, text=True,
            )
            if r.returncode == 0 and (r.stdout or '').strip():
                return True
            # ran but produced no packet — could be genuinely dead OR a transient
            # backend blip; report a clean failure and let the caller's retry decide.
            return False
        # Fallback for images without ffmpeg: first-block read.
        r = _sp.run(['dd', f'if={file_path}', 'bs=1M', 'count=1', 'of=/dev/null'],
                    timeout=timeout, capture_output=True)
        return r.returncode == 0
    except _sp.TimeoutExpired:
        return None
    except Exception as e:
        logger.debug(f'[NZBRepair] read probe error for {file_path!r}: {e}')
        return None


_EMPTY_READ_WARNED_AT = 0.0


def _reads_empty(file_path: str, timeout: int = 10):
    """True when the first block of the file reads back as 0 bytes.

    A dead release on cli_mount / a debrid mount fails its reads with an I/O
    error; it does not read as an empty file. An empty first read on a media
    file means this process's view of the mount is broken - seen live when
    cli_mount remounted its FUSE filesystem and the cli_debrid container kept
    the old, dead mount: every file listed fine but read 0 bytes, and the
    ffprobe gate rejected (and deleted) every good download. Returns None when
    the check itself couldn't run.
    """
    import subprocess as _sp
    try:
        r = _sp.run(['head', '-c', '4096', file_path], timeout=timeout, capture_output=True)
    except Exception:
        return None
    if r.returncode != 0:
        return False   # a real read error: let the normal probe judge it
    return len(r.stdout or b'') == 0


def probe_file_playable(location_on_disk: str, timeout: int = 10, attempts: int = 3):
    """Tri-state playability probe: True readable, False confidently dead, None inconclusive.

    Callers that must not act on an unverified file (repair, new-addition
    gates) use _verify_file_readable, which treats inconclusive as readable.
    """
    if not location_on_disk:
        return False
    import os as _os
    import time as _t
    # Translate /debrid/ path to the actual mount path inside the container.
    file_path = location_on_disk
    if location_on_disk.startswith('/debrid/'):
        mount = get_setting('Usenet Provider', 'mount_path', '/debrid').rstrip('/')
        file_path = mount + location_on_disk[len('/debrid'):]

    if not _os.path.exists(file_path):
        logger.debug(f'[NZBRepair] File not on mount: {file_path!r}')
        return False

    # A job folder is not a file: its st_size is 0 (always on Windows), which
    # read as "empty file" and rejected healthy releases. Probe the largest
    # video in it; a folder without one says nothing about playability.
    if _os.path.isdir(file_path):
        from utilities.paths import media_file_at
        inner = media_file_at(file_path)
        if not inner:
            logger.info(f'[NZBRepair] {file_path!r} is a folder with no video in it — not probing')
            return True
        file_path = inner

    # A file the mount itself lists as 0 bytes really is empty: it can't play,
    # and an empty read from it says nothing about the mount being stale. The
    # stale-mount case below is a file listed with its real size reading 0 bytes.
    try:
        if _os.stat(file_path).st_size == 0:
            logger.warning(f'[NZBRepair] {file_path!r} is 0 bytes on the mount — treating as unplayable')
            return False
    except OSError:
        pass

    if _reads_empty(file_path, timeout=timeout):
        global _EMPTY_READ_WARNED_AT
        if _t.monotonic() - _EMPTY_READ_WARNED_AT > 600:
            _EMPTY_READ_WARNED_AT = _t.monotonic()
            logger.error(
                f'[NZBRepair] {file_path!r} reads as 0 bytes. The mount looks stale in this '
                f'container (e.g. cli_mount remounted after this container started); restart '
                f'the cli_debrid container. Treating the probe as inconclusive, not as a dead file.')
        return None

    if _media_lacks_video(file_path, timeout=timeout):
        logger.warning(f'[NZBRepair] no video stream in {file_path!r} — treating as unplayable')
        return False

    # Pick a read offset deeper into the file (once per call — the retries below
    # then probe the SAME spot so they only ride out transient blips, not move the
    # goalposts). A RANDOM fraction in [0.2, 0.8] of the duration: well past the
    # cached header, away from the very end (padding/short-reads), and varied
    # across repair runs so partial rot elsewhere in the file is eventually
    # sampled instead of always testing one fixed point. Falls back to a
    # start/first-block read when the duration is unknown (or ffprobe is absent).
    import random as _rnd
    duration = _media_duration_seconds(file_path, timeout=timeout)
    offset = duration * _rnd.uniform(0.2, 0.8) if (duration and duration > 1) else None

    results = []
    for attempt in range(max(1, attempts)):
        res = _probe_readable_once(file_path, offset_seconds=offset, timeout=timeout)
        if res is True:
            return True
        results.append(res)
        if attempt < attempts - 1:
            _t.sleep(1.0)

    if any(r is None for r in results):
        return None

    logger.debug(f'[NZBRepair] read test failed across {len(results)} attempts for {file_path!r}')
    return False


def _verify_file_readable(location_on_disk: str, timeout: int = 10, attempts: int = 3) -> bool:
    """Return True if a file is confirmed-readable, False only if confidently dead.

    This guards the repair pipeline: a False here lets the engine delete + re-scrape
    the item, so the bias is deliberately CONSERVATIVE — on any inconclusive or
    transient signal we return True (keep the item) rather than risk deleting a
    good file. Lazy debrid/FUSE mounts routinely throw transient read errors when
    momentarily busy/unready (e.g. "transport endpoint not connected"), and a
    single failed read must never be read as 'dead' — that is exactly how a health
    check turns a server hiccup into a wave of false-positive deletions.

    Logic: succeed on any attempt → readable (True). Otherwise retry to ride out
    transient blips; conclude UNreadable (False) only when every attempt failed
    *cleanly* (the probe ran and got no data). If any attempt was inconclusive
    (timeout/error), assume readable (True).

    The read samples DEEP into the file (a random 20–80% point of its duration,
    constant across this call's retries but varied across runs) rather than the
    start, so a cached header can't mask a dead body and partial rot elsewhere is
    eventually sampled. Falls back to a start/first-block read when the duration
    is unknown or ffprobe is absent.
    """
    result = probe_file_playable(location_on_disk, timeout=timeout, attempts=attempts)
    if result is None:
        # Never got a clean answer — treat as readable so a busy/unready mount
        # can't trigger a false-positive repair/deletion.
        logger.info(
            f'[NZBRepair] readability inconclusive (mount busy/unready?) for '
            f'{location_on_disk!r} — treating as readable to avoid a false-positive repair'
        )
        return True
    return result


# ---------------------------------------------------------------------------
# Provider deletion
# ---------------------------------------------------------------------------

def _delete_from_provider(info_hash: str, entry_name: str) -> bool:
    """Delete a broken entry from the active provider."""
    try:
        result = _client().remove_nzb(info_hash, entry_name)
        if not result:
            logger.warning(f'[NZBRepair] Provider deletion returned False for {info_hash!r} ({entry_name!r})')
        return result
    except Exception as e:
        logger.warning(f'[NZBRepair] Provider deletion error for {info_hash!r}: {e}')
        return False


# ---------------------------------------------------------------------------
# Plex deletion
# ---------------------------------------------------------------------------

def _delete_from_plex(item: dict) -> bool:
    """
    Delete item from Plex library.
    Priority: ms_item_id (ratingKey) → location_on_disk path → title+S/E search.
    Returns True if deletion succeeded.
    """
    plex_url, plex_token, disabled = _plex_cfg()
    if disabled or not plex_url or not plex_token:
        return False

    title = item.get('title', '')
    media_type = item.get('type', 'movie')
    season = item.get('season_number')
    episode = item.get('episode_number')
    ms_item_id = item.get('ms_item_id')
    location_on_disk = item.get('location_on_disk')
    params = {'X-Plex-Token': plex_token}
    hdrs = {'Accept': 'application/json'}

    try:
        # Priority 1: ms_item_id (direct ratingKey — fastest and most precise)
        if ms_item_id:
            r = requests.delete(
                f'{plex_url}/library/metadata/{ms_item_id}',
                params=params, timeout=10,
            )
            if r.status_code in (200, 204):
                logger.info(f'[NZBRepair] Deleted from Plex via ms_item_id={ms_item_id}: {title!r}')
                return True
            logger.debug(f'[NZBRepair] ms_item_id delete returned {r.status_code} for {title!r}, trying fallback')

        # Priority 2: location_on_disk path match
        if location_on_disk:
            try:
                from utilities.plex_functions import remove_file_from_plex
                ep_title = item.get('episode_title') if media_type != 'movie' else None
                if remove_file_from_plex(title, location_on_disk, ep_title):
                    logger.info(f'[NZBRepair] Deleted from Plex via location_on_disk: {title!r}')
                    return True
            except Exception as _e:
                logger.debug(f'[NZBRepair] location_on_disk Plex delete error for {title!r}: {_e}')

        # Priority 3: title + season/episode search (last resort)
        if media_type == 'movie':
            r = requests.get(
                f'{plex_url}/library/all',
                params={**params, 'title': title, 'type': 1},
                headers=hdrs, timeout=10,
            )
            if r.status_code == 200:
                for m in r.json().get('MediaContainer', {}).get('Metadata', []):
                    key = m.get('ratingKey', '')
                    if key:
                        del_r = requests.delete(f'{plex_url}/library/metadata/{key}',
                                                params=params, timeout=10)
                        if del_r.status_code in (200, 204):
                            logger.info(f'[NZBRepair] Deleted from Plex via title search (movie): {title!r}')
                            return True
        else:
            r = requests.get(
                f'{plex_url}/library/all',
                params={**params, 'title': title, 'type': 2},
                headers=hdrs, timeout=10,
            )
            if r.status_code == 200:
                for show in r.json().get('MediaContainer', {}).get('Metadata', []):
                    show_key = show.get('ratingKey', '')
                    if not show_key:
                        continue
                    rs = requests.get(f'{plex_url}/library/metadata/{show_key}/children',
                                      params=params, headers=hdrs, timeout=10)
                    if rs.status_code != 200:
                        continue
                    for season_meta in rs.json().get('MediaContainer', {}).get('Metadata', []):
                        if season_meta.get('index') != season:
                            continue
                        season_key = season_meta.get('ratingKey', '')
                        if not season_key:
                            continue
                        re_ = requests.get(f'{plex_url}/library/metadata/{season_key}/children',
                                           params=params, headers=hdrs, timeout=10)
                        if re_.status_code != 200:
                            continue
                        for ep in re_.json().get('MediaContainer', {}).get('Metadata', []):
                            if ep.get('index') == episode:
                                ep_key = ep.get('ratingKey', '')
                                if ep_key:
                                    del_r = requests.delete(f'{plex_url}/library/metadata/{ep_key}',
                                                            params=params, timeout=10)
                                    if del_r.status_code in (200, 204):
                                        logger.info(f'[NZBRepair] Deleted from Plex via title search (episode): '
                                                    f'{title!r} S{season:02d}E{episode:02d}')
                                        return True
    except Exception as e:
        logger.warning(f'[NZBRepair] Plex delete error for {title!r}: {e}')
    return False


# ---------------------------------------------------------------------------
# Junk sources
# ---------------------------------------------------------------------------

def _resolve_repair_mount_path(location_on_disk: str) -> str:
    """Translate a DB location_on_disk path to the in-container mount path."""
    if not location_on_disk:
        return ''
    if location_on_disk.startswith('/debrid/'):
        mount = get_setting('Usenet Provider', 'mount_path', '/debrid').rstrip('/')
        return mount + location_on_disk[len('/debrid'):]
    return location_on_disk


def _junk_nzb_source_reason(item: dict, location_on_disk: str) -> Optional[str]:
    """Return a reason when the on-disk source looks like junk, not a segment repair case.

    Junk must never enter the repair pipeline — no replacement scrape, no submit,
    and no item state changes from repair (manual rescrape / junk cleanup handles those).
    """
    import os as _os_junk

    file_path = _resolve_repair_mount_path(location_on_disk)
    if not file_path or not _os_junk.path.isfile(file_path):
        return None

    basename = _os_junk.path.basename(file_path)
    from debrid.common.utils import is_unwanted_file
    if is_unwanted_file(basename):
        return 'sample/trailer filename'

    try:
        actual_size = _os_junk.path.getsize(file_path)
    except OSError:
        return None

    nzb_title = (
        item.get('original_scraped_torrent_title')
        or item.get('filled_by_title')
        or item.get('filled_by_file')
        or item.get('debrid_folder_name')
        or ''
    )
    from usenet.nzb_size_validation import individual_nzb_size_mismatch
    mismatch = individual_nzb_size_mismatch(item, nzb_title, actual_size)
    if mismatch:
        _actual, _expected, ratio = mismatch
        return f'size mismatch ({ratio * 100:.1f}% of advertised)'

    folder = _os_junk.path.dirname(file_path)
    try:
        from debrid.common.utils import is_video_file, filter_unwanted_video_files
        video_files = []
        for name in _os_junk.listdir(folder):
            path = _os_junk.path.join(folder, name)
            if _os_junk.path.isfile(path) and is_video_file(name):
                try:
                    video_files.append((name, _os_junk.path.getsize(path)))
                except OSError:
                    pass
        if len(video_files) > 1:
            filtered = filter_unwanted_video_files(video_files)
            if filtered:
                max_size = max(sz for _, sz in filtered)
                if max_size > 0 and actual_size < max_size * 0.05 and actual_size < 500 * 1024 * 1024:
                    return f'relative junk ({actual_size // (1024 ** 2)} MiB vs folder max {max_size // (1024 ** 3)} GiB)'
    except OSError:
        pass

    return None

# ---------------------------------------------------------------------------
# Manual actions
# ---------------------------------------------------------------------------

def send_item_to_wanted(item_id: int, broken_nzb_id: str = '') -> dict:
    """Repairs page button: send one item back to Wanted. Its current file stays
    in the library until a replacement is collected."""
    item = _find_db_item_by_id(item_id)
    if not item:
        return {'outcome': 'not_found', 'message': f'Item {item_id} not found'}
    torrent_id = str(item.get('filled_by_torrent_id') or '')
    protocol = protocol_of(item)
    broken_id = broken_nzb_id or activity_id(
        protocol, torrent_id[4:] if torrent_id.startswith('nzb:') else torrent_id)
    moved = send_broken_to_wanted(
        [item],
        broken_id=broken_id,
        broken_title=item.get('filled_by_title') or item.get('filled_by_file') or '',
        reason='sent back by hand',
        triggered_by='manual',
    )
    if not moved:
        return {'outcome': 'skipped',
                'message': f'Item is {item.get("state")}; only Collected, Checking or Upgrading items are sent back'}
    return {'outcome': 'ok',
            'message': 'Sent back to Wanted. The current file stays until a replacement is collected.'}


def repair_single_entry(entry_name: str) -> dict:
    """Repair one broken entry from the broken list by name."""
    entry = next((e for e in fetch_broken_items() if _entry_name(e) == entry_name), None)
    if not entry:
        return {'outcome': 'not_found', 'message': f'Entry {entry_name!r} not found in broken list'}
    with _repair_lock:
        summary = _run_repair_inner(triggered_by='manual_single', broken_entries=[entry])
    return {'outcome': 'ok', 'summary': summary}


# ---------------------------------------------------------------------------
# Main repair loop
# ---------------------------------------------------------------------------

_REASON_TEXT = {
    'usenet_segment_missing': 'missing usenet articles',
    'usenet_manifest_missing': 'segment map missing',
    'usenet_manifest_invalid': 'segment map corrupt',
    'media_probe_failed': 'file does not play',
    'media_no_playable_stream': 'no playable stream',
}


def _reason_text(entry: dict) -> str:
    reason = entry.get('failure_reason') or entry.get('reason') or ''
    text = _REASON_TEXT.get(reason, reason.replace('_', ' ') if reason else 'reported broken')
    if entry.get('via') in ('playback', 'prewarm'):
        text += ' during playback'
    return text


def run_repair(triggered_by: str = 'scheduled', broken_entries=None) -> dict:
    """Send every item whose usenet file the mount reports broken back to Wanted.

    One run at a time: the health-check tick, the repair task and the Repairs
    page can all start one.
    """
    from usenet import mount_cache_problem
    problem = mount_cache_problem.check()
    if problem:
        logger.warning(f'[Repair] {problem}: what looks broken may be fine. Nothing is repaired until it works')
        return {'skipped': 'cache_problem'}
    if not _repair_lock.acquire(blocking=False):
        logger.info(f'[NZBRepair] Repair already in progress — skipping {triggered_by!r} trigger')
        return {'skipped': 'already_running'}
    try:
        return _run_repair_inner(triggered_by=triggered_by, broken_entries=broken_entries)
    finally:
        _repair_lock.release()


def _match_broken_entry(entry, entry_name, info_hash, exact, triggered_by, summary):
    """The rows that play a broken entry's file. Returns None when the entry was
    dealt with here (a file no row plays, or an ambiguous match)."""
    if exact:
        item = _find_db_item_by_id(exact['cli_debrid_id'])
        if item and str(item.get('filled_by_torrent_id') or '') in (info_hash, f'nzb:{info_hash}'):
            return [item]
        if item:
            logger.info(
                '[NZBRepair] Item %s no longer plays job %s; not matching it by name',
                exact['cli_debrid_id'], info_hash,
            )
        return []

    db_items = []
    if info_hash:
        # A per-file report names the broken file: pin it to the row that plays
        # it, so a pack or a duplicate row isn't ambiguous.
        pinned = _resolve_broken_file(entry, info_hash)
        if pinned and pinned[0] == 'unused':
            file_name = entry.get('file_name') or ''
            cleared = _clear_unused_broken_file(entry, entry_name, info_hash, pinned[1])
            logger.info(
                f'[NZBRepair] {entry_name!r} — broken file {file_name!r} is not played by any of the '
                f'{len(pinned[1])} live item(s) on this job; '
                + ('hid it on the mount' if cleared else 'leaving it (mount did not accept the clear)')
            )
            log_once(broken_id=info_hash,
                     outcome='unused_file',
                     broken_nzb_title=f'{entry_name} — {file_name}' if file_name else entry_name,
                     triggered_by=triggered_by)
            summary['unused_files'] = summary.get('unused_files', 0) + 1
            return None
        if pinned:
            db_items = [pinned[1]]
        else:
            single = _find_db_item_by_info_hash(info_hash)
            if single:
                db_items = [single]

    # Name matching only when the hash is not authoritative.
    if not db_items and entry_name and not entry.get('hash_is_authoritative'):
        db_items = _find_db_items_by_entry_name(entry_name)

    if db_items is AMBIGUOUS:
        # Several versions match by name. Never guess, and never delete the job:
        # a live row we can't identify may need it.
        logger.warning(f'[NZBRepair] {entry_name!r} — ambiguous multi-version match, skipping')
        log_once(broken_id=info_hash or entry_name, outcome='ambiguous',
                 broken_nzb_title=entry_name, triggered_by=triggered_by)
        summary['ambiguous'] += 1
        return None
    return db_items


def _with_rows_on_the_same_file(rows, info_hash, file_name=''):
    """rows plus every other live row of the job that plays the same file: a
    double episode (S01E01E02) or one file shared by two versions. They break
    together, so they go back to Wanted together."""
    if not info_hash:
        return rows
    names = [file_name] if file_name else [r.get('filled_by_file') for r in rows if r.get('filled_by_file')]
    if not names:
        return rows
    try:
        conn = get_db_connection()
        try:
            live = [dict(r) for r in conn.execute(
                "SELECT * FROM media_items WHERE filled_by_torrent_id = ? "
                "AND state IN ('Collected','Checking','Upgrading')",
                (f'nzb:{info_hash}',),
            ).fetchall()]
        finally:
            conn.close()
    except Exception as e:
        logger.debug(f'[NZBRepair] same-file lookup error for {info_hash}: {e}')
        return rows
    have = {r['id'] for r in rows}
    extra = [r for r in live if r['id'] not in have and any(_row_plays_file(r, n) for n in names)]
    if extra:
        logger.info(f'[NZBRepair] {len(extra)} more item(s) play the same broken file: '
                    f'{[r["id"] for r in extra]}')
    return rows + extra


def _handle_orphan(entry_name, info_hash, exact, triggered_by, summary, entry=None):
    """A broken entry no live row plays. Clear it from the mount when nothing
    else depends on its job, so it stops being reported. A job Clyde never had
    (another app's) is only listed."""
    if not added_by_clyde(info_hash, 'usenet', entry or exact):
        logger.info(f'[NZBRepair] {entry_name!r} was not added by Clyde — leaving it alone')
        log_once(broken_id=info_hash or entry_name, outcome='not_clyde', broken_nzb_title=entry_name,
                 triggered_by=triggered_by)
        summary['not_clyde'] = summary.get('not_clyde', 0) + 1
        return
    if info_hash and rows_waiting_on(info_hash):
        # Another file of this job belongs to a row waiting for its replacement;
        # the replacement's cleanup removes the job.
        summary['waiting'] += 1
        return
    if info_hash and _count_live_items_for_hash(info_hash) != 0:
        # Live rows share the job (a pack, or two versions): deleting it would
        # take their files too.
        logger.warning(f'[NZBRepair] {entry_name!r} — job {info_hash} is still used by live items; leaving it')
        log_once(broken_id=info_hash, outcome='ambiguous', broken_nzb_title=entry_name,
                 triggered_by=triggered_by)
        summary['ambiguous'] += 1
        return
    if info_hash:
        logger.info(f'[NZBRepair] No live item plays {entry_name!r} — removing it from the mount')
        _delete_from_provider(info_hash, entry_name)
        if exact:
            # The mount keys broken health by entry name, so the delete alone
            # doesn't clear the record.
            acknowledge_stale_target(exact)
    log_once(broken_id=info_hash or entry_name, outcome='not_found', broken_nzb_title=entry_name,
             triggered_by=triggered_by)
    summary['not_found'] += 1


def _run_repair_inner(triggered_by: str = 'scheduled', *, broken_entries=None) -> dict:
    """Repair loop body; call with _repair_lock held."""

    summary = {
        'broken_found': 0,
        'matched': 0,
        'sent_to_wanted': 0,
        'waiting': 0,
        'skipped_junk_source': 0,
        'not_found': 0,
        'ambiguous': 0,
        'errors': 0,
    }
    if broken_entries is None:
        broken_entries = fetch_broken_items()
    summary['broken_found'] = len(broken_entries)
    if not broken_entries:
        logger.info('[NZBRepair] No broken items found — nothing to do')
        return summary
    logger.info(f'[NZBRepair] Processing {len(broken_entries)} broken entries')

    for entry in broken_entries:
        entry_name = _entry_name(entry)
        info_hash = entry.get('info_hash') or entry.get('hash') or ''
        if not info_hash and entry_name:
            info_hash = _resolve_info_hash_from_provider(entry_name)
        exact = _exact_target(entry, info_hash)
        try:
            if info_hash and rows_waiting_on(info_hash, entry.get('file_name') or ''):
                logger.debug(f'[NZBRepair] {entry_name!r} — already sent back, waiting for a replacement')
                note_waiting_given_up(info_hash, entry.get('file_name') or '', broken_id=info_hash,
                                      broken_title=entry_name, triggered_by=triggered_by)
                summary['waiting'] += 1
                continue

            db_items = _match_broken_entry(entry, entry_name, info_hash, exact, triggered_by, summary)
            if db_items is None:
                continue
            db_items = [i for i in db_items if i.get('state') in REPAIRABLE_STATES]

            # A Collected row matched by name may already play a different job: the
            # stale folder name just matches. Leave it alone.
            if info_hash:
                db_items = [i for i in db_items
                            if i.get('state') != 'Collected'
                            or (i.get('filled_by_torrent_id') or '') in (info_hash, f'nzb:{info_hash}')]

            # One broken file sends back only the items that play it, never the rest
            # of a pack. A report matched by release name that doesn't say which
            # file broke can't be pinned, so a multi-file release is left alone.
            if len(db_items) > 1 and not exact:
                file_name = entry.get('file_name') or ''
                if file_name:
                    db_items = [i for i in db_items if _row_plays_file(i, file_name)]
                elif len({(i.get('filled_by_file') or '').lower() for i in db_items}) > 1:
                    logger.warning(f'[NZBRepair] {entry_name!r} — {len(db_items)} items share it and the '
                                   f'broken file is not named; sending none back')
                    log_once(broken_id=info_hash or entry_name, outcome='ambiguous',
                             broken_nzb_title=entry_name, triggered_by=triggered_by)
                    summary['ambiguous'] += 1
                    continue
                if not db_items:
                    log_once(broken_id=info_hash or entry_name, outcome='ambiguous',
                             broken_nzb_title=f'{entry_name} — {file_name}', triggered_by=triggered_by)
                    summary['ambiguous'] += 1
                    continue

            if not db_items:
                _handle_orphan(entry_name, info_hash, exact, triggered_by, summary, entry)
                continue
            db_items = _with_rows_on_the_same_file(db_items, info_hash, entry.get('file_name') or '')
            summary['matched'] += len(db_items)

            rep = db_items[0]
            loc = rep.get('location_on_disk') or ''
            junk_reason = _junk_nzb_source_reason(rep, loc)
            if junk_reason:
                # A sample or wrong-size file: a junk cleanup or manual rescrape
                # deals with it, not repair.
                logger.info(f'[NZBRepair] {entry_name!r} — junk source ({junk_reason}); not repairing')
                log_once(broken_id=info_hash or entry_name, outcome='skipped_junk_source',
                         item_id=rep.get('id'), title=rep.get('title'), media_type=rep.get('type'),
                         season_number=rep.get('season_number'), episode_number=rep.get('episode_number'),
                         broken_nzb_title=entry_name, replacement_title=junk_reason,
                         triggered_by=triggered_by)
                summary['skipped_junk_source'] += 1
                continue

            # Proof before repair: a broken mark from a plain health check can be a
            # server hiccup, so read the file. A missing article, a lost segment map
            # or a failure during playback is proof already.
            reason = entry.get('failure_reason', '')
            proven = bool(exact) or entry.get('via') in ('playback', 'prewarm') or reason in (
                'usenet_segment_missing', 'usenet_manifest_missing', 'usenet_manifest_invalid',
            )
            loc_folder = os.path.basename(os.path.dirname(loc)) if loc else ''
            if loc and not proven and loc_folder == entry_name and _verify_file_readable(loc):
                logger.info(f'[NZBRepair] {entry_name!r} — marked broken but the file reads; not repairing')
                summary['skipped_playable'] = summary.get('skipped_playable', 0) + 1
                continue

            moved = send_broken_to_wanted(
                db_items,
                broken_id=info_hash or entry_name,
                broken_title=rep.get('debrid_folder_name') or rep.get('filled_by_file') or entry_name,
                reason=_reason_text(entry),
                triggered_by=triggered_by,
            )
            summary['sent_to_wanted'] += len(moved)
        except Exception as e:
            logger.error(f'[NZBRepair] Unhandled error for entry {entry_name!r}: {e}', exc_info=True)
            summary['errors'] += 1

    logger.info(f'[NZBRepair] Repair cycle complete: {summary}')
    return summary
