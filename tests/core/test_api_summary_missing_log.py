"""API Call Summary with no api_calls.log yet (fresh install, logs cleared):
both endpoints used to raise FileNotFoundError (HTTP 500)."""
from unittest import mock

import database  # noqa: F401  (app import order)
from routes import api_summary_routes as asr


def test_missing_log_gives_empty_results(tmp_path):
    with mock.patch.object(asr, 'API_LOG_FILE', str(tmp_path / 'api_calls.log')):
        assert dict(asr.process_log_entries('day')) == {}
        assert asr.get_latest_api_calls() == []
