#!/usr/bin/env python3
"""cli_battery logs through the main app's handlers (debug.log + console).

It used to own a battery_debug.log file and a console handler; both are gone,
so its records must propagate to the root logger and pick up its redaction.
The module is loaded from its file path so the package __init__ (sqlalchemy)
isn't needed.
"""

import importlib.util
import logging
import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LOGGER_CONFIG_PATH = os.path.join(PROJECT_ROOT, 'cli_battery', 'app', 'logger_config.py')


def _load_logger_config():
    sys.path.insert(0, PROJECT_ROOT)
    spec = importlib.util.spec_from_file_location('_battery_logger_config_under_test', LOGGER_CONFIG_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_battery_logger_has_no_own_handlers_and_propagates():
    logger = _load_logger_config().logger
    assert logger.name == 'cli_battery'
    assert logger.handlers == []
    assert logger.propagate is True


def test_battery_records_reach_root_handlers_and_are_redacted():
    from utilities.log_redaction import RedactingFormatter

    records = []

    class _Capture(logging.Handler):
        def emit(self, record):
            records.append(self.format(record))

    handler = _Capture()
    handler.setFormatter(RedactingFormatter('%(message)s'))
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        _load_logger_config().logger.warning('warning with api_key=abcdef1234567890abcdef')
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)

    assert records, 'battery record did not reach the root logger'
    assert 'abcdef1234567890abcdef' not in records[-1]


def test_no_battery_debug_log_file_is_created(tmp_path, monkeypatch):
    monkeypatch.setenv('USER_LOGS', str(tmp_path))
    _load_logger_config().logger.info('hello')
    assert not (tmp_path / 'battery_debug.log').exists()
