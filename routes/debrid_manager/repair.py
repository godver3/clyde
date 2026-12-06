"""Repair Manager: usenet and debrid health, broken files and the repair log on
one page. Every repair sends the broken file's item back to Wanted
(utilities.repair); the old file stays until a replacement is collected.

Part of the Debrid Manager blueprint (routes/debrid_manager_routes.py).
"""
from flask import jsonify
import logging
from flask import request
import threading
import time
from routes.debrid_manager_routes import (
    debrid_manager_bp,
)
from routes.models import admin_or_admin_token_required


def _http_error(status):
    """Error text for a failed mount call (status None = never answered)."""
    return 'the mount is unreachable' if status is None else f'the mount returned HTTP {status}'


_repair_thread = None
_repair_progress = {}  # shared state for the running manual repair


def _engines():
    """(protocol, engine) for each repair engine with a mount behind it."""
    from usenet import debrid_repair_engine, repair_engine
    from usenet.base import REPAIR_API, supports
    found = []
    for protocol, engine in (('usenet', repair_engine), ('debrid', debrid_repair_engine)):
        try:
            client = engine._client()
            if client is not None and supports(client, REPAIR_API) and client.is_enabled():
                found.append((protocol, engine))
        except Exception as e:
            logging.debug(f'[Repairs] No {protocol} mount: {e}')
    return found


def _broken_row(protocol, entry):
    broken_files = entry.get('broken_files')
    files = broken_files if isinstance(broken_files, list) else []
    info_hash = (entry.get('info_hash') or entry.get('hash')
                 or (files[0].get('info_hash') if files else '') or '')
    reason = (entry.get('failure_reason') or entry.get('reason')
              or (files[0].get('reason') or files[0].get('failure_reason') if files else '') or '')
    return {
        'protocol': protocol,
        'entry_name': entry.get('entry_name') or entry.get('name') or entry.get('title') or '',
        'info_hash': info_hash,
        'reason': reason,
        'file_name': entry.get('file_name') or '',
        'broken_files': files,
        'broken_count': entry.get('broken_count') or len(files) or (broken_files if isinstance(broken_files, int) else 0),
        'job_id': entry.get('job_id') or '',
        'is_ghost': entry.get('is_ghost') is True,
        'readd': protocol == 'debrid' and reason in ('missing_provider_link', 'hoster_unavailable'),
    }


@debrid_manager_bp.route('/api/repairs/summary')
def repairs_summary():
    """Mount health per protocol and 30-day repair counts."""
    try:
        from database.nzb_repair_activity import get_repair_stats
        health = {}
        for protocol, engine in _engines():
            try:
                health[protocol] = engine.get_health_summary() or {}
            except Exception as e:
                logging.debug(f'[Repairs] {protocol} health summary failed: {e}')
                health[protocol] = {}
        return jsonify(success=True, health=health, activity=get_repair_stats(days=30))
    except Exception as e:
        logging.error(f'[Repairs] summary error: {e}')
        return jsonify(success=False, error=str(e))


@debrid_manager_bp.route('/api/repairs/broken')
def repairs_broken():
    """Broken files the mount reports now, usenet and debrid together."""
    try:
        items = []
        for protocol, engine in _engines():
            try:
                items += [_broken_row(protocol, e) for e in engine.fetch_broken_items()]
            except Exception as e:
                logging.warning(f'[Repairs] {protocol} broken list failed: {e}')
        return jsonify(success=True, items=items, count=len(items))
    except Exception as e:
        logging.error(f'[Repairs] broken list error: {e}')
        return jsonify(success=False, error=str(e))


@debrid_manager_bp.route('/api/repairs/fix', methods=['POST'])
@admin_or_admin_token_required
def repairs_fix():
    """Repair one broken entry now: send its item(s) back to Wanted, or re-add a
    debrid torrent whose link is missing (readd)."""
    try:
        body = request.get_json(silent=True) or {}
        protocol = body.get('protocol')
        entry_name = (body.get('entry_name') or '').strip()
        if not entry_name:
            return jsonify(success=False, error='entry_name required'), 400
        if protocol == 'usenet':
            from usenet.repair_engine import repair_single_entry
            result = repair_single_entry(entry_name)
        elif protocol == 'debrid':
            from usenet.debrid_repair_engine import reinsert_entry, replace_entry
            info_hash = (body.get('info_hash') or '').strip()
            broken_files = body.get('broken_files')
            if not isinstance(broken_files, list):
                broken_files = None
            if body.get('readd'):
                result = reinsert_entry(entry_name, info_hash, force=True, broken_files=broken_files)
            else:
                result = replace_entry(entry_name, info_hash, broken_files=broken_files,
                                       job_id=(body.get('job_id') or '').strip())
        else:
            return jsonify(success=False, error='protocol must be usenet or debrid'), 400
        return jsonify(success=True, result=result)
    except Exception as e:
        logging.error(f'[Repairs] fix error: {e}', exc_info=True)
        return jsonify(success=False, error=str(e))


@debrid_manager_bp.route('/api/repairs/send_to_wanted', methods=['POST'])
@admin_or_admin_token_required
def repairs_send_to_wanted():
    """Send one library item back to Wanted from the repair log."""
    try:
        body = request.get_json(silent=True) or {}
        item_id = body.get('item_id')
        if not item_id:
            return jsonify(success=False, error='item_id required'), 400
        from usenet.repair_engine import send_item_to_wanted
        result = send_item_to_wanted(int(item_id), body.get('broken_nzb_id') or '')
        return jsonify(success=result.get('outcome') == 'ok', result=result)
    except Exception as e:
        logging.error(f'[Repairs] send_to_wanted error: {e}', exc_info=True)
        return jsonify(success=False, error=str(e))


@debrid_manager_bp.route('/api/repairs/run', methods=['POST'])
@admin_or_admin_token_required
def repairs_run():
    """Repair everything the mounts report broken now, in the background."""
    global _repair_thread, _repair_progress
    if _repair_thread and _repair_thread.is_alive():
        return jsonify(success=False, message='A repair is already running')
    engines = _engines()
    _repair_progress = {'status': 'running', 'summary': None, 'error': None, 'started_at': time.time()}

    def _run():
        summary = {}
        try:
            for protocol, engine in engines:
                if protocol == 'debrid':
                    try:
                        engine.delete_ghost_health_records()
                    except Exception as ghost_err:
                        logging.warning(f'[Repairs] Ghost cleanup failed (continuing): {ghost_err}')
                summary[protocol] = engine.run_repair(triggered_by='manual')
            _repair_progress.update(status='done', summary=summary)
        except Exception as e:
            logging.error(f'[Repairs] run error: {e}', exc_info=True)
            _repair_progress.update(status='error', error=str(e), summary=summary)

    _repair_thread = threading.Thread(target=_run, daemon=True, name='manual-repair')
    _repair_thread.start()
    return jsonify(success=True, message='Repair started')


@debrid_manager_bp.route('/api/repairs/progress')
def repairs_progress():
    is_running = bool(_repair_thread and _repair_thread.is_alive())
    return jsonify(success=True, is_running=is_running, **_repair_progress)


@debrid_manager_bp.route('/api/repairs/scan', methods=['POST'])
@admin_or_admin_token_required
def repairs_scan():
    """Check Clyde's files on the mounts now, one at a time (other apps' releases are
    never checked). ?full=true checks every file, else those not checked this week."""
    from usenet.repair_engine import start_check_pass
    if not _engines():
        return jsonify(success=False, error='No mount with health checks is set up')
    full = request.args.get('full', 'false').lower() in ('true', '1', 'yes')
    if not start_check_pass(full=full):
        return jsonify(success=False, error='A check is already running')
    return jsonify(success=True, message=f'{"Full" if full else "Partial"} check of Clyde\'s files started')


@debrid_manager_bp.route('/api/repairs/scan/status')
def repairs_scan_status():
    """Whether a check of Clyde's files (or a mount-wide health run) is running."""
    try:
        from usenet.repair_engine import check_pass_running
        if check_pass_running():
            return jsonify(success=True, is_scanning=True)
        for _, engine in _engines():
            data = engine._client().get_repair_status()
            if not data:
                continue
            active_run = data.get('active_run') or (data.get('value') or {}).get('active_run')
            if active_run is not None and (active_run or {}).get('status', '') in ('running', 'pending', ''):
                return jsonify(success=True, is_scanning=True, active_run=active_run)
        return jsonify(success=True, is_scanning=False)
    except Exception as e:
        logging.debug(f'[Repairs] scan status error: {e}')
        return jsonify(success=True, is_scanning=False)


@debrid_manager_bp.route('/api/repairs/scan/stop', methods=['POST'])
@admin_or_admin_token_required
def repairs_scan_stop():
    try:
        from usenet.repair_engine import stop_check_pass
        stopped = stop_check_pass()
        statuses = [engine._client().stop_repair() for _, engine in _engines()]
        if stopped or any(s == 200 for s in statuses):
            return jsonify(success=True, message='Check stop requested')
        return jsonify(success=False, error=_http_error(statuses[0] if statuses else None))
    except Exception as e:
        logging.error(f'[Repairs] stop scan error: {e}')
        return jsonify(success=False, error=str(e))


@debrid_manager_bp.route('/api/repairs/activity')
def repairs_activity():
    """Paginated repair log. source=usenet|debrid narrows it."""
    try:
        from database.nzb_repair_activity import get_repair_activity
        limit = int(request.args.get('limit', 25))
        offset = int(request.args.get('offset', 0))
        source = request.args.get('source') if request.args.get('source') in ('usenet', 'debrid') else None
        rows, total = get_repair_activity(limit=limit, offset=offset,
                                          outcome=request.args.get('outcome') or None, source=source)
        return jsonify(success=True, rows=rows, total=total)
    except Exception as e:
        logging.error(f'[Repairs] activity error: {e}')
        return jsonify(success=False, error=str(e))


@debrid_manager_bp.route('/api/repairs/activity/clear', methods=['POST'])
@admin_or_admin_token_required
def repairs_activity_clear():
    """Clear the repair log (log only: no media, media-server entries or jobs change)."""
    try:
        from database.nzb_repair_activity import clear_repair_activity
        source = request.args.get('source') if request.args.get('source') in ('usenet', 'debrid') else None
        return jsonify(success=True, deleted=clear_repair_activity(source=source))
    except Exception as e:
        logging.error(f'[Repairs] activity clear error: {e}')
        return jsonify(success=False, error=str(e))


class _RepairScanWindowChanged(Exception):
    pass


def _repair_scan_history(limit, offset, *, action=None, window_start=None, started_only=False):
    from database.repair_scan import change_repair_scan_control, get_repair_scan_history, repair_scan_control_lock
    from usenet.repair_window import _configured_window, repair_scan_window

    with repair_scan_control_lock:
        now, bounds, window_open, control = repair_scan_window()
        target_window_start = bounds[0] if bounds else None
        if action is not None:
            if window_start != target_window_start:
                raise _RepairScanWindowChanged
            state = control['action'] if control else None
            if action == 'pause':
                if not window_open:
                    raise ValueError('You can only pause while the repair window is open.')
                if state:
                    raise ValueError(f'This repair window is already {state}.')
            if action == 'resume' and (not window_open or state != 'paused'):
                raise ValueError('You can only resume a paused scan while its window is open.')
            if action == 'skip' and state == 'skipped':
                raise ValueError('This repair window is already skipped.')
            if action == 'unskip' and (window_open or state != 'skipped'):
                raise ValueError('You can only undo a skip before the skipped window opens.')
            control = change_repair_scan_control(action, control, bounds, now, window_open)
        runs, total, status = get_repair_scan_history(
            limit, offset, started_before=now.timestamp() if started_only else None,
        )
        window = _configured_window()
        status.update(
            configured=window is not None,
            window_start=window[0].isoformat(timespec='minutes') if window else '',
            window_end=window[1].isoformat(timespec='minutes') if window else '',
            timezone=str(now.tzinfo),
            next_window_at=bounds[0] if bounds and not window_open else None,
            target_window_start=target_window_start,
            window_open=window_open,
            control={key: control[key] for key in ('action', 'window_start')} if control else None,
        )
    return runs, total, status


@debrid_manager_bp.route('/api/repair/scan/runs')
def repair_scan_runs():
    """Return paginated rolling scan history and the current repair window."""
    from database.repair_scan import REPAIR_SCAN_RUN_LIMIT

    try:
        limit = min(REPAIR_SCAN_RUN_LIMIT, max(1, request.args.get('limit', 20, type=int)))
        offset = min(REPAIR_SCAN_RUN_LIMIT, max(0, request.args.get('offset', 0, type=int)))
        runs, total, status = _repair_scan_history(
            limit, offset, started_only=request.args.get('started_only') == '1',
        )
        return jsonify(success=True, total=total, status=status, runs=runs)
    except Exception as exc:
        logging.exception('[RepairScan] Could not load scan history')
        return jsonify(success=False, error=str(exc))


@debrid_manager_bp.route('/api/repair/scan/control', methods=['POST'])
@admin_or_admin_token_required
def repair_scan_control():
    data = request.get_json(silent=True)
    action = data.get('action') if isinstance(data, dict) else None
    if action not in ('pause', 'resume', 'skip', 'unskip'):
        return jsonify(success=False, error='Choose pause, resume, skip, or unskip.'), 400
    window_start = data.get('window_start')
    if type(window_start) not in (int, float):
        return jsonify(success=False, error='Choose a target repair window. Refresh and try again.'), 400
    try:
        _, _, status = _repair_scan_history(0, 0, action=action, window_start=window_start)
        return jsonify(success=True, status=status)
    except _RepairScanWindowChanged:
        return jsonify(success=False, error='The window changed; refresh and try again.'), 409
    except ValueError as exc:
        return jsonify(success=False, error=str(exc)), 400
    except Exception:
        logging.exception('[RepairScan] Could not change scan control')
        return jsonify(success=False, error='Could not change the nightly scan.'), 500


@debrid_manager_bp.route('/api/debrid/repair/delete_ghost_entries', methods=['POST'])
@admin_or_admin_token_required
def debrid_delete_ghost_entries():
    """Delete all ghost entries from cli_mount's repair health records."""
    try:
        from usenet.debrid_repair_engine import delete_ghost_health_records
        result = delete_ghost_health_records()
        msg = f'Deleted {result["deleted"]} ghost health records ({result["skipped"]} real entries skipped, {result["errors"]} errors)'
        return jsonify(success=True, message=msg, **result)
    except Exception as e:
        logging.error(f'[DebridRepair] delete_ghost_entries error: {e}', exc_info=True)
        return jsonify(success=False, error=str(e))


@debrid_manager_bp.route('/api/debrid/repair/delete_ghost_single', methods=['POST'])
@admin_or_admin_token_required
def debrid_delete_ghost_single():
    """Delete a single ghost health record by entry name."""
    try:
        from usenet.debrid_repair_engine import _dcy_cfg, _client
        body = request.get_json(silent=True) or {}
        entry_name = (body.get('entry_name') or '').strip()
        if not entry_name:
            return jsonify(success=False, error='entry_name required'), 400
        url, _ = _dcy_cfg()
        if not url:
            return jsonify(success=False, error='cli_mount not configured')
        status = _client().delete_repair_health(entry_name)
        if status == 200:
            logging.info(f'[DebridRepair] Deleted ghost health record: {entry_name!r}')
            return jsonify(success=True)
        return jsonify(success=False, error=_http_error(status))
    except Exception as e:
        logging.error(f'[DebridRepair] delete_ghost_single error: {e}', exc_info=True)
        return jsonify(success=False, error=str(e))
