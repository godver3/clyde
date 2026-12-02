"""ExcludeFilter must not crash on log records whose msg is not a string."""
import logging
import unittest

from logging_config import ExcludeFilter


def _record(msg, args=None, filename='app.py'):
    rec = logging.LogRecord('t', logging.INFO, '/x/' + filename, 1, msg, args, None)
    return rec


class ExcludeFilterTests(unittest.TestCase):
    def setUp(self):
        self.f = ExcludeFilter()

    def test_non_str_messages_pass(self):
        for msg in ({'a': 1}, 42, ValueError('boom'), None, ['x']):
            self.assertTrue(self.f.filter(_record(msg)), msg)

    def test_profiling_still_excluded_case_insensitive(self):
        self.assertFalse(self.f.filter(_record('Profiling took 3s')))
        self.assertFalse(self.f.filter(_record('%s took 3s', ('profiling',))))

    def test_bad_format_args_do_not_raise(self):
        self.assertTrue(self.f.filter(_record('value %d', ('not-a-number',))))
        self.assertFalse(self.f.filter(_record('profiling %d', ('nope',))))

    def test_excluded_files_and_item_tracker(self):
        self.assertFalse(self.f.filter(_record('hi', filename='rebulk.py')))
        rec = _record('hi')
        rec.name = 'item_tracker'
        self.assertFalse(self.f.filter(rec))

    def test_normal_message_passes(self):
        self.assertTrue(self.f.filter(_record('hello')))


if __name__ == '__main__':
    unittest.main()
