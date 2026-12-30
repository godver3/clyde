"""Scraping > Stalled Download Timeout Minutes sets the Checking no-progress window.

Slow uncached downloads used to be removed from debrid whenever their progress %
sat still for a fixed 5 minutes, even while still downloading.
"""
import unittest
from unittest import mock

import database  # noqa: F401  (app import order; queue_manager first is circular)
from queues import checking_queue as cq
from queues.checking_queue import CheckingQueue
from utilities.settings_schema import SETTINGS_SCHEMA


class StalledDownloadTimeoutTest(unittest.TestCase):
    def _minutes(self, value):
        with mock.patch.object(cq, 'get_setting', return_value=value):
            return CheckingQueue._stalled_download_timeout_minutes()

    def test_uses_setting(self):
        self.assertEqual(self._minutes(60), 60)
        self.assertEqual(self._minutes('45'), 45)

    def test_never_below_old_window(self):
        self.assertEqual(self._minutes(0), 5)
        self.assertEqual(self._minutes(2), 5)
        self.assertEqual(self._minutes(None), 5)
        self.assertEqual(self._minutes('junk'), 5)

    def test_schema_default_and_placement(self):
        scraping = SETTINGS_SCHEMA['Scraping']
        self.assertEqual(scraping['stalled_download_timeout_minutes']['default'], 5)
        keys = list(scraping)
        self.assertEqual(keys.index('stalled_download_timeout_minutes'),
                         keys.index('uncached_content_handling') + 1)


if __name__ == '__main__':
    unittest.main()
