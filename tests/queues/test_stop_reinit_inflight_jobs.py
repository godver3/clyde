"""stop() must not deadlock on a running job, and reinitialize() must not overlap it.

stop() used shutdown(wait=True), which waits for running jobs while holding
APScheduler's _jobstores_lock; a job that calls scheduler.get_jobs() (heartbeat
watchdog, pause_queue, schedule snapshot) then blocks forever.

reinitialize() shut down with wait=False and started a new scheduler at once, so
a queue job still running on the old executor ran alongside the new scheduler's
copy of the same queue and processed items twice.
"""
import datetime
import threading
import time
import unittest
from unittest import mock

import database  # noqa: F401  (app import order; run_program first is circular)
from apscheduler.schedulers.background import BackgroundScheduler
from queues.run_program import ProgramRunner


def _runner(scheduler=None):
    runner = object.__new__(ProgramRunner)  # not __new__: that returns the shared singleton
    runner.scheduler = scheduler
    runner.scheduler_lock = threading.RLock()
    runner._running_task_lock = threading.Lock()
    runner.currently_executing_tasks = set()
    runner._running = True
    runner._initializing = False
    runner._stopping = False
    runner._reinitializing = False
    return runner


class StopWithJobCallingGetJobsTest(unittest.TestCase):
    def test_stop_does_not_deadlock_when_running_job_calls_get_jobs(self):
        scheduler = BackgroundScheduler()
        runner = _runner(scheduler)
        started = threading.Event()
        release = threading.Event()
        result = {}

        def job():
            with runner._running_task_lock:
                runner.currently_executing_tasks.add('probe')
            try:
                started.set()
                release.wait(10)
                result['jobs'] = scheduler.get_jobs()  # needs _jobstores_lock
            finally:
                with runner._running_task_lock:
                    runner.currently_executing_tasks.discard('probe')

        scheduler.start()
        # An interval job like Clyde's own tasks (runs now, then hourly): a one-shot
        # job is removed by the scheduler thread after it runs, which can race the
        # shutdown and raise in that thread (a test-only flake).
        scheduler.add_job(job, 'interval', hours=1, id='probe',
                          next_run_time=datetime.datetime.now(datetime.timezone.utc))
        self.assertTrue(started.wait(5))

        stopper = threading.Thread(target=runner.stop, daemon=True)
        stopper.start()
        deadline = time.monotonic() + 5
        while scheduler.running and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(scheduler.running)   # stop() has begun shutting down
        release.set()                         # the job now calls get_jobs() mid-stop

        stopper.join(10)
        self.assertFalse(stopper.is_alive(), "stop() deadlocked against a job calling get_jobs()")
        self.assertIn('jobs', result)
        self.assertIsNone(runner.scheduler)

    def test_stop_gives_up_waiting_after_the_bound(self):
        scheduler = BackgroundScheduler()
        runner = _runner(scheduler)
        runner._STOP_INFLIGHT_WAIT_SECONDS = 0.3
        runner.currently_executing_tasks.add('stuck')
        scheduler.start()
        start = time.monotonic()
        runner.stop()
        self.assertLess(time.monotonic() - start, 5)
        self.assertFalse(runner._running)


class ReinitializeWaitsForQueueJobsTest(unittest.TestCase):
    def _reinit(self, runner):
        seen = {}

        def fake_init(self_):
            with self_._running_task_lock:
                seen['inflight_at_init'] = set(self_.currently_executing_tasks)

        with mock.patch.object(ProgramRunner, '__init__', fake_init):
            runner.reinitialize()
        return seen

    def test_waits_for_inflight_queue_job_before_building_new_scheduler(self):
        runner = _runner(mock.MagicMock(running=True))
        runner._running = False
        runner.currently_executing_tasks.add('Wanted')

        def finish():
            time.sleep(0.4)
            with runner._running_task_lock:
                runner.currently_executing_tasks.discard('Wanted')

        threading.Thread(target=finish, daemon=True).start()
        seen = self._reinit(runner)
        self.assertEqual(seen['inflight_at_init'], set())
        runner.scheduler.shutdown.assert_called_once_with(wait=False)

    def test_does_not_wait_for_non_queue_jobs(self):
        runner = _runner(mock.MagicMock(running=True))
        runner._running = False
        runner.currently_executing_tasks.add('task_heartbeat')
        start = time.monotonic()
        seen = self._reinit(runner)
        self.assertLess(time.monotonic() - start, 2)
        self.assertEqual(seen['inflight_at_init'], {'task_heartbeat'})

    def test_wait_is_bounded(self):
        runner = _runner(mock.MagicMock(running=True))
        runner._running = False
        runner._REINIT_INFLIGHT_WAIT_SECONDS = 0.3
        runner.currently_executing_tasks.add('Wanted')
        start = time.monotonic()
        self._reinit(runner)
        self.assertLess(time.monotonic() - start, 5)
        self.assertFalse(runner._reinitializing)


if __name__ == '__main__':
    unittest.main()
