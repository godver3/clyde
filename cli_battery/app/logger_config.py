"""cli_battery's logger.

Battery runs inside the main app, so its records go to the main app's
handlers (debug.log and the console, set up by logging_config.setup_logging)
and follow the same logging level and redaction. It used to write its own
battery_debug.log with a separate console handler.
"""
import logging

logger = logging.getLogger('cli_battery')
