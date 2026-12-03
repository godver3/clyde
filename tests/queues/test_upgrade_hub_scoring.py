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


def test_nzb_phase_scores_through_the_shared_runner(monkeypatch):
    import database.nzb_feed_history as history
    import database.nzb_upgrade as nu
    monkeypatch.setattr(zu, '_SCORING_PAUSE_SECONDS', 0)
    monkeypatch.setattr(nu, 'get_newznab_scrapers', lambda: [object()])
    monkeypatch.setattr(history, 'sync_feeds', lambda scrapers: None)
    monkeypatch.setattr(history, 'load_pool', lambda: {'movie': [{}], 'tv': [{}]})
    threads = set()

    def scan(result):
        def run(*args):
            threads.add(threading.get_ident())
            if args[0] == 'bad':
                raise ValueError('bad item')
            return result
        return run

    monkeypatch.setattr(nu, 'scan_nzb_movie', scan('movie'))
    monkeypatch.setattr(nu, 'scan_nzb_episode', scan('episode'))
    monkeypatch.setattr(nu, 'scan_nzb_season_pack', scan('pack'))
    progress = []
    upgrades, packs = nu.scan_nzb_upgrades(
        ['m1', 'bad'], ['e1', 'e2'], {('tt1', 1): ['e1']}, 5, 0.5, 'Default', frozenset(),
        progress_callback=lambda done, total: progress.append((done, total)))
    assert sorted(upgrades) == ['episode', 'episode', 'movie']
    assert packs == ['pack']
    assert progress == [(n, 5) for n in range(1, 6)]
    assert len(threads) <= zu._SCORING_WORKERS


def test_playback_repairs_do_not_share_the_scheduled_task_worker():
    import database  # noqa: F401  (app import order)
    from queues.run_program import _build_scheduler_config
    from queues.runner import task_registry as reg
    _, executors, _ = _build_scheduler_config()
    assert reg.executor_for('task_nzb_playback_repair_completion') == 'repair'
    # Same one-worker pool, so the two never overlap.
    assert reg.executor_for('task_nzb_playback_cleanup_retry') == 'repair'
    assert executors['repair']._pool._max_workers == 1
    assert {s.executor for s in reg._SPECS} <= set(executors)
