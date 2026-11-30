"""api_summary_routes: summary parse is cached; latest calls only read the log tail."""
import os
from datetime import datetime

import pytest

import database  # noqa: F401  (app import order)

from routes import api_summary_routes as asr


def _line(ts, method, url):
    return f"{ts.strftime('%Y-%m-%d %H:%M:%S')} - INFO - {method} {url}\n"


@pytest.fixture
def log_file(tmp_path, monkeypatch):
    path = tmp_path / 'api_calls.log'
    monkeypatch.setattr(asr, 'API_LOG_FILE', str(path))
    asr._summary_cache.clear()
    yield path
    asr._summary_cache.clear()


def test_summary_is_cached_and_not_reparsed(log_file, monkeypatch):
    now = datetime.now()
    log_file.write_text(_line(now, 'GET', 'api.example.com/x') * 3)
    calls = []
    real = asr._process_log_entries_uncached
    monkeypatch.setattr(asr, '_process_log_entries_uncached', lambda tf: calls.append(tf) or real(tf))

    first = asr.process_log_entries('day')
    assert first[now.strftime('%Y-%m-%d')]['api.example.com'] == 3
    # file grows, but within the TTL the cached summary is served
    with open(log_file, 'a') as f:
        f.write(_line(now, 'GET', 'api.example.com/y'))
    assert asr.process_log_entries('day') == first
    assert calls == ['day']
    # other time frames are cached separately
    asr.process_log_entries('hour')
    assert calls == ['day', 'hour']


def test_summary_cache_returns_copies(log_file):
    now = datetime.now()
    log_file.write_text(_line(now, 'GET', 'a.com/x'))
    first = asr.process_log_entries('day')
    first[now.strftime('%Y-%m-%d')]['a.com'] = 999
    assert asr.process_log_entries('day')[now.strftime('%Y-%m-%d')]['a.com'] == 1


def test_summary_cache_expires_and_handles_rotation(log_file, monkeypatch):
    now = datetime.now()
    log_file.write_text(_line(now, 'GET', 'a.com/x') * 5)
    asr.process_log_entries('day')
    # rotation: file shrank -> cache dropped immediately
    log_file.write_text(_line(now, 'GET', 'a.com/x'))
    assert asr.process_log_entries('day')[now.strftime('%Y-%m-%d')]['a.com'] == 1
    # TTL expiry
    with open(log_file, 'a') as f:
        f.write(_line(now, 'GET', 'a.com/x'))
    monkeypatch.setattr(asr, '_SUMMARY_CACHE_TTL', 0)
    assert asr.process_log_entries('day')[now.strftime('%Y-%m-%d')]['a.com'] == 2


def test_latest_calls_reads_tail_newest_first(log_file):
    now = datetime.now()
    # ~4 MB of old lines that must not need parsing
    log_file.write_text(''.join(_line(now, 'GET', f'old.com/{i}') for i in range(60000))
                        + _line(now, 'POST', 'new.com/a') + _line(now, 'GET', 'new.com/b'))
    calls = asr.get_latest_api_calls(limit=2)
    assert [c['endpoint'] for c in calls] == ['b', 'a']
    assert calls[0]['domain'] == 'new.com' and calls[1]['method'] == 'POST'
    assert len(asr.get_latest_api_calls(limit=100)) == 100


def test_latest_calls_small_file_and_no_trailing_newline(log_file):
    now = datetime.now()
    log_file.write_text(_line(now, 'GET', 'a.com/1') + _line(now, 'GET', 'a.com/2').rstrip('\n'))
    calls = asr.get_latest_api_calls()
    assert [c['endpoint'] for c in calls] == ['2', '1']


def test_realtime_poll_skips_hidden_tab():
    html = open(os.path.join(os.path.dirname(__file__), '..', '..', 'templates', 'realtime_api_calls.html')).read()
    assert 'document.hidden' in html
