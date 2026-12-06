"""Daily admission window for automatic NZB and debrid repairs."""

from datetime import datetime, time, timedelta, timezone
import logging
import re
from threading import Lock

REPAIR_TASKS = frozenset({'task_repair_broken_nzbs', 'task_repair_broken_debrids'})
_TIME_FORMAT = re.compile(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]')
_INVALID_WARNING_LOCK = Lock()
_invalid_warning_logged = False


def _in_window(current, start, end):
    if start < end:
        return start <= current < end
    return current >= start or current < end


def _configured_window():
    global _invalid_warning_logged

    from utilities.settings import get_setting

    start, end = (
        get_setting('Repairs', f'window_{edge}', '')
        for edge in ('start', 'end')
    )
    if start in ('', None) or end in ('', None):
        return None
    if not all(isinstance(value, str) and _TIME_FORMAT.fullmatch(value) for value in (start, end)):
        with _INVALID_WARNING_LOCK:
            if not _invalid_warning_logged:
                logging.warning(
                    '[RepairWindow] Invalid repair window %r–%r. Expected HH:MM. Allowing automatic repairs.',
                    start, end,
                )
                _invalid_warning_logged = True
        return None
    if start == end:
        return None

    return time.fromisoformat(start), time.fromisoformat(end)


def repair_window_configured() -> bool:
    return _configured_window() is not None


def _local_window(now):
    window = _configured_window()
    if window is None:
        return None
    start, end = window

    from metadata.metadata import _get_local_timezone

    tz = _get_local_timezone()
    if now is None:
        now = datetime.now(tz)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=tz)
    else:
        now = now.astimezone(tz)
    return start, end, now


def _outside_window(now):
    window = _local_window(now)
    if window is not None:
        start, end, local_now = window
        if not _in_window(local_now.time(), start, end):
            return window
    return None


def current_repair_window_bounds(now=None) -> tuple[float, float] | None:
    """Return the opening and closing epoch times for the active window."""
    window = _local_window(now)
    if window is None:
        return None
    start, end, local_now = window
    if not _in_window(local_now.time(), start, end):
        return None

    # Traverse real minutes, including skipped and repeated local hours.
    minute = timedelta(minutes=1)
    opening = local_now.astimezone(timezone.utc).replace(second=0, microsecond=0)
    closing = opening + minute
    while _in_window((opening - minute).astimezone(local_now.tzinfo).time(), start, end):
        opening -= minute
    while _in_window(closing.astimezone(local_now.tzinfo).time(), start, end):
        closing += minute
    return opening.timestamp(), closing.timestamp()


def _log_deferral(label, start, end, now):
    logging.info('[%s] Outside repair window %s–%s (%s) — deferring',
                 label, start.isoformat(timespec='minutes'), end.isoformat(timespec='minutes'), now.tzinfo)


def is_within_repair_window(now=None, *, log_prefix=None) -> bool:
    """Check the local window, including its start and excluding its end."""
    outside = _outside_window(now)
    if outside is not None and log_prefix:
        _log_deferral(log_prefix, *outside)
    return outside is None


def next_repair_window_opening(now=None, *, log_prefix=None) -> datetime | None:
    """Return the first eligible instant if the window is closed, else None."""
    outside = _outside_window(now)
    if outside is None:
        return None
    start, end, local_now = outside
    if log_prefix:
        _log_deferral(log_prefix, *outside)

    # Step through real minutes so skipped and repeated local times work on DST
    # transitions, including a window wholly inside a skipped hour.
    candidate = local_now.astimezone(timezone.utc).replace(second=0, microsecond=0)
    while True:
        candidate += timedelta(minutes=1)
        local_candidate = candidate.astimezone(local_now.tzinfo)
        if _in_window(local_candidate.time(), start, end):
            return local_candidate


def repair_scan_window():
    """Return the current or upcoming bounds and expire stale scan controls."""
    from database.repair_scan import expire_repair_scan_control, read_repair_scan_control
    from metadata.metadata import _get_local_timezone

    now = datetime.now(_get_local_timezone())
    current = current_repair_window_bounds(now)
    next_opening = next_repair_window_opening(now) if current is None else None
    bounds = current or (current_repair_window_bounds(next_opening) if next_opening else None)
    control = expire_repair_scan_control(read_repair_scan_control(), bounds[0] if bounds else None)
    return now, bounds, current is not None, control


# ---- legacy scan toggles ----------------------------------------------------------
# Setting a window switches the monthly NZB scan and the debrid scan off (the rolling
# scan replaces them); clearing it puts them back the way they were. Manual repairs
# from the usenet and debrid manager screens are unaffected either way.

def _section_has_window(section) -> bool:
    section = section if isinstance(section, dict) else {}
    start, end = section.get('window_start'), section.get('window_end')
    return (all(isinstance(v, str) and _TIME_FORMAT.fullmatch(v) for v in (start, end))
            and start != end)


def _saved_toggles_path():
    import os
    return os.path.join(os.environ.get('USER_DB_CONTENT', '/user/db_content'),
                        'repair_window_toggles.json')


def sync_legacy_repair_toggles(old_section, new_section, runner=None, get_setting=None):
    """Switch the legacy repair scans off when a window is first set, and restore
    their previous on/off state when it is cleared. Returns the changes made."""
    import json
    import os
    from queues.runner import task_registry

    was_set, now_set = _section_has_window(old_section), _section_has_window(new_section)
    if was_set == now_set:
        return {}
    if get_setting is None:
        from utilities.settings import get_setting
    defaults = task_registry.default_enabled(get_setting)
    overrides = task_registry.load_overrides()
    path = _saved_toggles_path()

    if now_set:
        previous = {t: overrides.get(t, t in defaults) for t in sorted(REPAIR_TASKS)}
        try:
            with open(path + '.tmp', 'w') as f:
                json.dump(previous, f)
            os.replace(path + '.tmp', path)
        except OSError as exc:
            logging.warning('[RepairWindow] Could not save repair scan toggles: %s', exc)
        target = dict.fromkeys(previous, False)
    else:
        try:
            with open(path) as f:
                saved = task_registry.carry_renamed(json.load(f))
        except (OSError, ValueError, AttributeError):
            saved = {}
        target = {t: bool(saved.get(t, t in defaults)) for t in sorted(REPAIR_TASKS)}
        try:
            os.remove(path)
        except OSError:
            pass

    for task, on in target.items():
        if runner is not None and hasattr(runner, 'enabled_tasks'):
            if getattr(runner, 'scheduler', None) is None:
                # Program stopped: Start schedules from enabled_tasks, so update it directly.
                (runner.enabled_tasks.add if on else runner.enabled_tasks.discard)(task)
            else:
                try:
                    if on and task not in runner.enabled_tasks:
                        runner.enable_task(task)
                    elif not on and task in runner.enabled_tasks:
                        runner.disable_task(task)
                except Exception as exc:
                    logging.warning('[RepairWindow] Could not switch %s live: %s', task, exc)
                    (runner.enabled_tasks.add if on else runner.enabled_tasks.discard)(task)
        if on == (task in defaults):
            overrides.pop(task, None)
        else:
            overrides[task] = on
    task_registry._write_toggles_file(overrides)
    logging.info('[RepairWindow] Repair window %s: %s', 'set' if now_set else 'cleared',
                 ', '.join(f"{t} {'on' if on else 'off'}" for t, on in target.items()))
    return target
