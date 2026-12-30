"""Tools -> Curtain Call: retire watched or forgotten titles after a Leaving Soon grace period."""

import logging
import threading

from flask import Blueprint, jsonify, render_template, request

from routes.models import admin_required
from utilities.settings import get_setting, set_setting

curtain_call_bp = Blueprint('curtain_call', __name__)

_SECTION = 'Library Cleanup'
_job = {'running': False, 'kind': None}


def _settings_payload() -> dict:
    from database.library_cleanup import load_config
    cfg = load_config()
    out = {'enabled': cfg['enabled'], 'viewer_mode': cfg['viewer_mode'], 'grace_days': cfg['grace_days'],
           'max_deletes_per_run': cfg['max_deletes_per_run'],
           'protect_plex_watchlist': cfg['protect_plex_watchlist']}
    for name, rule in cfg['rules'].items():
        out[f'{name}_enabled'] = rule['enabled']
        out[f'{name}_days'] = rule['days']
    return out


def _valid_settings(data: dict) -> dict:
    from database.library_cleanup import RULES, VIEWER_MODES
    clean = {}
    for key in ('enabled', 'protect_plex_watchlist'):
        if key in data:
            clean[key] = bool(data[key])
    if data.get('viewer_mode') in VIEWER_MODES:
        clean['viewer_mode'] = data['viewer_mode']
    for key, minimum in (('grace_days', 1), ('max_deletes_per_run', 0)):
        if key in data:
            try:
                clean[key] = max(minimum, int(float(data[key])))
            except (TypeError, ValueError):
                pass
    for name in RULES:
        if f'{name}_enabled' in data:
            clean[f'{name}_enabled'] = bool(data[f'{name}_enabled'])
        if f'{name}_days' in data:
            try:
                clean[f'{name}_days'] = max(0, int(float(data[f'{name}_days'])))
            except (TypeError, ValueError):
                pass
    return clean


def _background(kind: str, dry_run: bool = False):
    from database.library_cleanup import run_library_cleanup

    def work():
        try:
            run_library_cleanup(dry_run)
        finally:
            _job['running'] = False
    _job.update({'running': True, 'kind': kind})
    threading.Thread(target=work, daemon=True, name='curtain-call').start()


@curtain_call_bp.route('/curtain-call')
@admin_required
def page():
    return render_template('curtain_call.html')


@curtain_call_bp.route('/curtain-call/api/status')
@admin_required
def status():
    from database.library_cleanup import get_status
    return jsonify({'success': True, 'settings': _settings_payload(), 'running': _job['running'],
                    **get_status()})


@curtain_call_bp.route('/curtain-call/api/settings', methods=['POST'])
@admin_required
def save_settings():
    data = request.get_json(silent=True) or {}
    clean = _valid_settings(data)
    was_enabled = bool(get_setting(_SECTION, 'enabled', False))
    for key, value in clean.items():
        set_setting(_SECTION, key, value)
    if was_enabled and clean.get('enabled') is False:
        _background('teardown')  # removes the Leaving Soon collection and clears flags
    return jsonify({'success': True, 'settings': _settings_payload()})


@curtain_call_bp.route('/curtain-call/api/preview', methods=['POST'])
@admin_required
def preview():
    from database.library_cleanup import run_library_cleanup
    try:
        # the page sends what's on screen, so Preview works before Save and while Curtain Call is off
        overrides = _valid_settings(request.get_json(silent=True) or {})
        return jsonify(run_library_cleanup(dry_run=True, overrides=overrides))
    except Exception as e:
        logging.error(f"[CurtainCall] Preview failed: {e}", exc_info=True)
        return jsonify({'success': False, 'message': str(e)}), 500


@curtain_call_bp.route('/curtain-call/api/run', methods=['POST'])
@admin_required
def run_now():
    if _job['running']:
        return jsonify({'success': False, 'message': 'Already running'}), 409
    if not get_setting(_SECTION, 'enabled', False):
        return jsonify({'success': False, 'message': 'Switch Curtain Call on first'}), 400
    _background('run')
    return jsonify({'success': True, 'message': 'Started'})


@curtain_call_bp.route('/curtain-call/api/exclusions', methods=['POST'])
@admin_required
def add_exclusion():
    from database.library_cleanup import add_exclusion as add
    d = request.get_json(silent=True) or {}
    try:
        entry = add(d.get('type'), d.get('imdb'), d.get('tmdb'), d.get('title', ''))
    except ValueError as e:
        return jsonify({'success': False, 'message': str(e)}), 400
    return jsonify({'success': True, 'exclusion': entry})


@curtain_call_bp.route('/curtain-call/api/exclusions/remove', methods=['POST'])
@admin_required
def remove_exclusion():
    from database.library_cleanup import remove_exclusion as remove
    d = request.get_json(silent=True) or {}
    return jsonify({'success': remove(d.get('type'), d.get('imdb'), d.get('tmdb'))})


@curtain_call_bp.route('/curtain-call/api/allow-again', methods=['POST'])
@admin_required
def allow_again():
    from database.library_cleanup import allow_again as allow
    d = request.get_json(silent=True) or {}
    return jsonify(allow(str(d.get('key') or '')))


@curtain_call_bp.route('/curtain-call/api/box-office')
@admin_required
def box_office():
    from database.box_office import get_box_office
    try:
        data = get_box_office(request.args.get('viewer', 'all'), request.args.get('days', '90'),
                              force=request.args.get('refresh') == '1')
        return jsonify({'success': True, **data})
    except Exception as e:
        logging.error(f"[CurtainCall] Box Office failed: {e}", exc_info=True)
        return jsonify({'success': False, 'message': str(e)}), 500
