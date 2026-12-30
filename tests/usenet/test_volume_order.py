#!/usr/bin/env python3
"""
Check of old cli_mount imports whose RAR volumes were joined in the wrong
order: both clients call the same API, and the Automation routes turn its
answers into something the page can show. The check itself is tested in Go.
"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from flask import Flask

import database  # noqa: F401  (first: routes and debrid import each other)

from usenet import base


class ClientPaths(unittest.TestCase):
    def calls(self, client):
        seen = []

        def call(method, path, **kw):
            seen.append((method.upper(), path, kw.get('params')))
            return 200, {}

        with mock.patch.object(client, '_call', side_effect=call):
            client.volume_order_status()
            client.volume_order_status(estimate=True)
            client.volume_order_run()
            client.volume_order_run(again=True)
            client.volume_order_stop()
            client.volume_order_action('fix', 'a/b')
        return seen

    def expected(self, prefix):
        return [('GET', prefix, None), ('GET', prefix, {'estimate': '1'}),
                ('POST', prefix + '/run', None), ('POST', prefix + '/run', {'again': '1'}),
                ('POST', prefix + '/stop', None), ('POST', prefix + '/fix/a%2Fb', None)]

    def test_both_backends_use_the_same_api(self):
        from usenet.builtin_client import BuiltinClient
        from usenet.climount_client import CliMountClient
        for cls, prefix in ((BuiltinClient, '/volume-order'), (CliMountClient, '/api/volume-order')):
            client = cls.__new__(cls)
            self.assertTrue(base.supports(client, base.VOLUME_ORDER), cls.__name__)
            self.assertEqual(self.calls(client), self.expected(prefix), cls.__name__)


class Routes(unittest.TestCase):
    def ask(self, method, answer, *args, capable=True):
        from routes.program_operation_routes import _volume_order_call
        client = mock.Mock()
        getattr(client, method).return_value = answer
        with Flask(__name__).test_request_context(), \
                mock.patch('usenet.get_usenet_client', return_value=client), \
                mock.patch('usenet.base.supports', return_value=capable):
            r = _volume_order_call(method, *args)
        r, code = r if isinstance(r, tuple) else (r, 200)
        return r.get_json(), code

    def test_status_is_passed_on(self):
        body, code = self.ask('volume_order_status', (200, {'migrated': 3}), False)
        self.assertEqual((body['success'], body['migrated'], code), (True, 3, 200))

    def test_hidden_without_support(self):
        for answer, capable in (((None, None), False), ((404, {'error': 'x'}), True)):  # other backend, older cli_mount
            body, code = self.ask('volume_order_status', answer, False, capable=capable)
            self.assertEqual((body, code), ({'success': False, 'supported': False}, 200))

    def test_errors_say_why(self):
        body, code = self.ask('volume_order_action', (409, {'error': 'the file is being played'}), 'fix', 'j')
        self.assertEqual((body['success'], body['error'], code), (False, 'the file is being played', 409))
        body, code = self.ask('volume_order_action', (404, {'error': 'not found'}), 'fix', 'j')
        self.assertEqual((body['error'], code), ('not found', 409))
        body, code = self.ask('volume_order_run', (None, None), False)
        self.assertEqual((body['success'], code), (False, 502))


if __name__ == '__main__':
    unittest.main()
