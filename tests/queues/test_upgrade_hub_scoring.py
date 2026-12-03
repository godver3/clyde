"""Upgrade Hub scoring must not starve the rest of Clyde or flood the log."""
import logging
import threading

import database.zilean_upgrade as zu


def test_scoring_uses_few_threads_and_returns_every_result(monkeypatch):
    monkeypatch.setattr(zu, '_SCORING_PAUSE_SECONDS', 0)
    threads = {'cpu': set(), 'net': set()}

    def work(kind, n):
        threads[kind].add(threading.get_ident())
        if n == 7:
            raise ValueError('bad item')
        return n

    done, failed = [], []

    def on_done(key, future):
        (failed if future.exception() else done).append(key)

    total = zu._SCORING_BATCH * 2 + 5
    jobs = ((n % 10 == 0, n, work, ('net' if n % 10 == 0 else 'cpu', n)) for n in range(total))
    zu._run_scoring(jobs, 20, on_done)

    assert failed == [7]
    assert sorted(done) == [n for n in range(total) if n != 7]
    assert len(threads['cpu']) <= zu._SCORING_WORKERS
    assert not threads['cpu'] & threads['net']


def test_hard_filters_log_one_line_per_item(caplog):
    releases = [{'title': f'Show S01E01 720p {n}', 'parsed_info': {'resolution': '720p'}} for n in range(30)]
    releases.append({'title': 'Show S01E01 1080p', 'parsed_info': {'resolution': '1080p'}})
    with caplog.at_level(logging.DEBUG, logger=zu.logger.name):
        kept = zu._apply_version_hard_filters(
            releases, {'max_resolution': '1080p', 'resolution_wanted': '>='}, label='Show S1E1')
    assert [r['title'] for r in kept] == ['Show S01E01 1080p']
    lines = [r.getMessage() for r in caplog.records if 'Hard filter' in r.getMessage()]
    assert len(lines) == 1
    assert "30 of 31" in lines[0] and 'resolution 720p x30' in lines[0] and 'Show S1E1' in lines[0]
