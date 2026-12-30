"""The settings-page key check knows Premiumize (it used to say "Unsupported")."""
from unittest import mock

import ast
import types

import requests

from tests._source import project_source

# routes/settings_validation_routes.py can't be imported on its own (circular
# import through debrid), so run just validate_debrid_api_key from its source.
_SRC = project_source('routes/settings_validation_routes.py')
_FN = next(n for n in ast.walk(ast.parse(_SRC))
           if isinstance(n, ast.FunctionDef) and n.name == 'validate_debrid_api_key')
svr = types.SimpleNamespace(requests=mock.Mock(exceptions=requests.exceptions))
_ns = {'requests': svr.requests}
exec(compile(ast.Module(body=[_FN], type_ignores=[]), 'settings_validation_routes', 'exec'), _ns)
svr.validate_debrid_api_key = _ns['validate_debrid_api_key']


def _resp(status, payload=None):
    r = mock.Mock()
    r.status_code = status
    r.json.return_value = payload if payload is not None else {}
    return r


def test_valid_key_passes():
    with mock.patch.object(svr.requests, 'get', return_value=_resp(200, {'status': 'success', 'customer_id': 1})) as get:
        ok, msg = svr.validate_debrid_api_key('abc123', 'Premiumize')
    assert ok, msg
    assert get.call_args.kwargs['params'] == {'apikey': 'abc123'}
    assert 'premiumize.me/api/account/info' in get.call_args.args[0]


def test_bad_key_reports_premiumize_message():
    payload = {'status': 'error', 'message': 'Not logged in.'}
    with mock.patch.object(svr.requests, 'get', return_value=_resp(200, payload)):
        ok, msg = svr.validate_debrid_api_key('nope', 'Premiumize')
    assert not ok
    assert 'Not logged in.' in msg
    assert 'Unsupported' not in msg


def test_timeout():
    with mock.patch.object(svr.requests, 'get', side_effect=requests.exceptions.Timeout()):
        ok, msg = svr.validate_debrid_api_key('abc123', 'Premiumize')
    assert not ok
    assert 'Timeout' in msg
