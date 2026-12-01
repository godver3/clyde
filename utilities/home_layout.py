"""Per-user Home page layout (show/hide, order, width of each section).

The section registry lives here and nowhere else: the template and JS get it
passed in. Layouts are stored in ``{USER_CONFIG}/home_layouts.json``::

    {"version": 1, "layouts": {"<user id | _shared>": {"sections": [
        {"id": "recently_aired", "width": 4, "hidden": false}, ...]}}}

``_shared`` is used when the user system is off. A user who never customised
has no entry and gets DEFAULT_ORDER exactly as the page always looked.
"""
import copy
import json
import logging
import os
import threading

from utilities.atomic_io import atomic_write_bytes

logger = logging.getLogger(__name__)

SHARED_KEY = '_shared'
MAX_PAYLOAD_BYTES = 8192
# Desktop grid is 12 columns. narrow=4, half=6, wide=8, full=12.
WIDTH_LABELS = {4: 'Narrow', 6: 'Half', 8: 'Wide', 12: 'Full', 'auto': 'Auto'}
_ALL_WIDTHS = (4, 6, 8, 12)

# Order here IS the default order. width 'auto' = full width, or a third when
# the Compact toggle is on (that is how these three panels always behaved).
SECTIONS = [
    {'id': 'collection_stats_tangerine', 'label': 'Library stats', 'width': 12, 'widths': (12,),
     'condition': None},
    {'id': 'cmdbar', 'label': 'Terminal', 'width': 12, 'widths': (6, 8, 12),
     'condition': 'admin (or user system off)'},
    {'id': 'mount_now_playing', 'label': 'Now playing from the mount', 'width': 12, 'widths': _ALL_WIDTHS,
     'condition': 'built-in mount selected, admin (or user system off)'},
    {'id': 'recently_aired', 'label': 'Recently aired', 'width': 4, 'widths': _ALL_WIDTHS, 'condition': None},
    {'id': 'airing_soon', 'label': 'Airing soon', 'width': 4, 'widths': _ALL_WIDTHS, 'condition': None},
    {'id': 'upcoming_releases', 'label': 'Upcoming releases', 'width': 4, 'widths': _ALL_WIDTHS,
     'condition': None},
    {'id': 'tmdb_notice', 'label': 'TMDB key notice', 'width': 12, 'widths': (6, 8, 12),
     'condition': 'poster view and no TMDB key set'},
    {'id': 'recently_added_movies', 'label': 'Recently added movies', 'width': 'auto',
     'widths': _ALL_WIDTHS + ('auto',), 'condition': None},
    {'id': 'recently_added_shows', 'label': 'Recently added shows', 'width': 'auto',
     'widths': _ALL_WIDTHS + ('auto',), 'condition': None},
    {'id': 'recently_upgraded', 'label': 'Recently upgraded', 'width': 'auto',
     'widths': _ALL_WIDTHS + ('auto',), 'condition': None},
]
SECTION_BY_ID = {s['id']: s for s in SECTIONS}
DEFAULT_ORDER = [s['id'] for s in SECTIONS]

_lock = threading.Lock()


class LayoutError(ValueError):
    pass


def _file_path():
    return os.path.join(os.environ.get('USER_CONFIG', '/user/config'), 'home_layouts.json')


def default_layout():
    return [{'id': s['id'], 'width': s['width'], 'hidden': False} for s in SECTIONS]


def registry_for_client():
    """JSON-safe registry for the template/JS."""
    return [{'id': s['id'], 'label': s['label'], 'default_width': s['width'],
             'widths': list(s['widths'])} for s in SECTIONS]


def validate_layout(payload):
    """Strictly validate a client payload; return a clean list of section dicts.

    Only known ids, allowed widths, boolean hidden. Unknown keys are dropped.
    Sections missing from the payload are merged back in by resolve().
    """
    if not isinstance(payload, dict):
        raise LayoutError('Body must be a JSON object')
    items = payload.get('sections')
    if not isinstance(items, list):
        raise LayoutError('"sections" must be a list')
    if len(items) > len(SECTIONS):
        raise LayoutError('Too many sections')
    clean, seen = [], set()
    for item in items:
        if not isinstance(item, dict):
            raise LayoutError('Each section must be an object')
        sid = item.get('id')
        if not isinstance(sid, str) or sid not in SECTION_BY_ID:
            raise LayoutError('Unknown section id')
        if sid in seen:
            raise LayoutError('Duplicate section id')
        seen.add(sid)
        spec = SECTION_BY_ID[sid]
        width = item.get('width', spec['width'])
        # type check rejects bool/float lookalikes (True == 1, 4.0 == 4)
        if type(width) not in (int, str) or width not in spec['widths']:
            raise LayoutError('Width not allowed for this section')
        hidden = item.get('hidden', False)
        if not isinstance(hidden, bool):
            raise LayoutError('"hidden" must be true or false')
        clean.append({'id': sid, 'width': width, 'hidden': hidden})
    return clean


def resolve(saved):
    """Merge a saved list with the registry: sections the saved layout lacks
    (added in a later version) land after their default predecessor, visible."""
    result = []
    seen = set()
    for item in saved or []:
        sid = item.get('id') if isinstance(item, dict) else None
        spec = SECTION_BY_ID.get(sid)
        if not spec or sid in seen:
            continue
        width = item.get('width', spec['width'])
        if type(width) not in (int, str) or width not in spec['widths']:
            width = spec['width']
        result.append({'id': sid, 'width': width, 'hidden': item.get('hidden') is True})
        seen.add(sid)
    for idx, sid in enumerate(DEFAULT_ORDER):
        if sid in seen:
            continue
        spec = SECTION_BY_ID[sid]
        entry = {'id': sid, 'width': spec['width'], 'hidden': False}
        pos = 0
        for prev in reversed(DEFAULT_ORDER[:idx]):
            if prev in seen:
                pos = next(i for i, r in enumerate(result) if r['id'] == prev) + 1
                break
        result.insert(pos, entry)
        seen.add(sid)
    return result


def storage_key(user_system_enabled, current_user):
    """Key for the layout file; None = nobody to store for (API token client)."""
    if not user_system_enabled:
        return SHARED_KEY
    if current_user is not None and getattr(current_user, 'is_authenticated', False):
        uid = getattr(current_user, 'id', None)
        if uid is not None:
            return str(uid)
    return None


def _read_all():
    try:
        with open(_file_path(), 'r', encoding='utf-8') as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}
    layouts = data.get('layouts') if isinstance(data, dict) else None
    return layouts if isinstance(layouts, dict) else {}


def load_layout(key):
    """(sections, customized) for a key; the default when nothing is saved."""
    if key is None:
        return default_layout(), False
    entry = _read_all().get(key)
    if not isinstance(entry, dict) or not isinstance(entry.get('sections'), list):
        return default_layout(), False
    return resolve(entry['sections']), True


def _write_all(layouts):
    payload = json.dumps({'version': 1, 'layouts': layouts}, indent=1).encode('utf-8')
    atomic_write_bytes(_file_path(), payload)


def save_layout(key, payload):
    clean = validate_layout(payload)
    with _lock:
        layouts = _read_all()
        layouts[key] = {'sections': clean}
        _write_all(layouts)
    return resolve(clean)


def reset_layout(key):
    with _lock:
        layouts = _read_all()
        if key in layouts:
            del layouts[key]
            _write_all(layouts)
    return default_layout()
