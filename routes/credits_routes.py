"""Clyde 1.0 one-time contributors/credits popup: data + seen-state API.

GET  /base/api/credits       -> {"success": true, "show": bool, "version": str, "data": {...} or null when show is false}
POST /base/api/credits/seen  -> {"success": true}

The contributor data is a committed snapshot (static/data/contributors.json,
built by scripts/generate_contributors.py) because the released app has no .git.
"""
import json
import logging
import os
import re
import sys
import tempfile
import threading

from flask import Blueprint, jsonify, request
from flask_login import current_user

from .models import user_required

credits_bp = Blueprint('credits', __name__)

CREDITS_KEY = 'credits_1.0'
SEEN_FILE_NAME = 'credits_seen.json'
ANONYMOUS_ID = 'anonymous'

_seen_lock = threading.Lock()


def _app_root():
    if getattr(sys, 'frozen', False):
        return sys._MEIPASS
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _data_path():
    return os.path.join(_app_root(), 'static', 'data', 'contributors.json')


def _seen_path():
    # Same resolution as the rest of Clyde's config files.
    return os.path.join(os.environ.get('USER_CONFIG', '/user/config'), SEEN_FILE_NAME)


def read_version():
    """Contents of version.txt, or '' when missing/unreadable."""
    try:
        with open(os.path.join(_app_root(), 'version.txt'), 'r') as f:
            return f.read().strip()
    except Exception as e:
        logging.debug("credits: could not read version.txt: %s", e)
        return ''


def is_version_1_or_later(version):
    """True when the major version is >= 1. '1.0.0', '1.0.0-beta', 'v2.1' -> True;
    missing or unparseable -> False."""
    m = re.match(r'^\s*v?(\d+)', version or '')
    return bool(m) and int(m.group(1)) >= 1


def load_seen():
    """Seen state as {key: [user ids]}. A missing or corrupt file means nothing seen."""
    try:
        with open(_seen_path(), 'r') as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        logging.warning("credits: ignoring unreadable %s: %s", SEEN_FILE_NAME, e)
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: [str(u) for u in v] for k, v in data.items() if isinstance(v, list)}


def _save_seen(data):
    """Atomic write: temp file in the same directory, then replace."""
    path = _seen_path()
    directory = os.path.dirname(path) or '.'
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix='.credits_seen.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w') as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _user_id():
    try:
        if current_user and current_user.is_authenticated:
            return str(current_user.get_id())
    except Exception:
        pass
    return ANONYMOUS_ID


def has_seen(user_id, key=CREDITS_KEY):
    return user_id in load_seen().get(key, [])


def mark_seen(user_id, key=CREDITS_KEY):
    with _seen_lock:
        data = load_seen()
        users = data.setdefault(key, [])
        if user_id not in users:
            users.append(user_id)
            _save_seen(data)


def load_contributors():
    try:
        with open(_data_path(), 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        logging.error("credits: could not load contributors.json: %s", e)
        return None


@credits_bp.route('/api/credits', methods=['GET'])
@user_required
def get_credits():
    version = read_version()
    force = request.args.get('force', '').lower() in ('1', 'true', 'yes')
    show = force or (is_version_1_or_later(version) and not has_seen(_user_id()))
    # Every page asks on load; send the ~15 KB snapshot only when it will be shown.
    return jsonify({
        'success': True,
        'show': bool(show),
        'version': version,
        'data': load_contributors() if show else None,
    })


@credits_bp.route('/api/credits/seen', methods=['POST'])
@user_required
def post_credits_seen():
    try:
        mark_seen(_user_id())
    except Exception as e:
        logging.error("credits: could not save seen state: %s", e)
        return jsonify({'success': False, 'error': 'Could not save seen state'}), 500
    return jsonify({'success': True})
