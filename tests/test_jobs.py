"""The job runner: state machine, waits, cancellation and the main-thread hop."""

from __future__ import annotations

import sys
import threading
import time
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from procedural_compute.core.jobs import main_queue
from procedural_compute.core.jobs.job import (
    BlenderUnresponsive,
    Job,
    JobContext,
    JobState,
    StaleScene,
    Wait,
)
from procedural_compute.core.jobs.runner import Runner
from procedural_compute.core.jobs.settings import RunSettings, apply_to_scene


class _Clock:
    def __init__(self, value=0.0):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


def _make_job(script, plan=None, epoch=None):
    job = Job(kind="test", label="test", plan=plan,
              scene_epoch=main_queue.current_scene_epoch() if epoch is None else epoch)
    job.iter = script(JobContext(job), plan)
    return job


def _drain_until(runner, clock, condition, limit=200):
    for _ in range(limit):
        if condition():
            return
        runner.tick(now=clock.value)
        clock.advance(1.0)
        main_queue.drain()
    raise AssertionError("job did not finish")


class StateMachineTests(unittest.TestCase):
    def setUp(self):
        main_queue.drain()

    def test_a_job_runs_to_done_and_keeps_its_result(self):
        clock = _Clock()
        runner = Runner(clock=clock)

        def script(ctx, plan):
            ctx.phase("working")
            yield ctx.wait(0)
            return {"ok": True}

        job = _make_job(script)
        runner.submit(job)
        _drain_until(runner, clock, lambda: job.is_terminal)
        self.assertEqual(job.state, JobState.DONE)
        self.assertEqual(job.result, {"ok": True})
        self.assertEqual(job.phase, "working")

    def test_wait_parks_the_job_without_blocking(self):
        clock = _Clock()
        runner = Runner(clock=clock)

        def script(ctx, plan):
            yield ctx.wait(30)
            return "resumed"

        job = _make_job(script)
        runner.submit(job)
        runner.tick(now=clock.value)
        self.assertEqual(job.state, JobState.WAITING)
        runner.tick(now=clock.value + 1)
        self.assertEqual(job.state, JobState.WAITING)
        clock.advance(31)
        runner.tick(now=clock.value)
        main_queue.drain()
        self.assertEqual(job.state, JobState.DONE)
        self.assertEqual(job.result, "resumed")

    def test_a_worker_exception_fails_the_job_and_the_next_one_runs(self):
        clock = _Clock()
        runner = Runner(clock=clock)

        def broken(ctx, plan):
            raise ValueError("boom")
            yield  # unreachable: keeps this a generator script

        def fine(ctx, plan):
            yield ctx.wait(0)
            return "fine"

        first = _make_job(broken)
        second = _make_job(fine)
        runner.submit(first)
        runner.submit(second)
        _drain_until(runner, clock, lambda: first.is_terminal and second.is_terminal)
        self.assertEqual(first.state, JobState.FAILED)
        self.assertIn("boom", first.error)
        self.assertEqual(second.state, JobState.DONE)
        self.assertEqual(second.result, "fine")

    def test_cancellation_during_a_wait_is_seen_at_the_next_wake_up(self):
        clock = _Clock()
        runner = Runner(clock=clock)

        def script(ctx, plan):
            yield ctx.wait(600)
            return "never"

        job = _make_job(script)
        runner.submit(job)
        runner.tick(now=clock.value)
        self.assertEqual(job.state, JobState.WAITING)
        job.cancel.set()
        runner.tick(now=clock.value + 0.1)   # a cancel wakes the waiter early
        main_queue.drain()
        self.assertEqual(job.state, JobState.CANCELLED)

    def test_a_cancelled_step_ends_the_job(self):
        clock = _Clock()
        runner = Runner(clock=clock)

        def script(ctx, plan):
            ctx.check_cancel()
            yield ctx.wait(0)
            return "never"

        job = _make_job(script)
        job.cancel.set()
        runner.submit(job)
        _drain_until(runner, clock, lambda: job.is_terminal)
        self.assertEqual(job.state, JobState.CANCELLED)

    def test_stale_scene_rejects_the_main_call(self):
        job = Job(kind="test", label="test", scene_epoch=main_queue.current_scene_epoch())
        errors = []

        def worker():
            try:
                JobContext(job).main("apply", lambda: 1)
            except BaseException as exc:   # noqa: BLE001 - reported to the test
                errors.append(exc)

        main_queue.bump_scene_epoch()
        thread = threading.Thread(target=worker)
        thread.start()
        while thread.is_alive():
            main_queue.drain()
        thread.join()
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], StaleScene)

    def test_main_call_timeout_raises_blender_unresponsive(self):
        job = Job(kind="test", label="test", scene_epoch=main_queue.current_scene_epoch())
        errors = []

        def worker():
            try:
                main_queue.call_on_main(job, lambda: 1, timeout=0.05)
            except BaseException as exc:   # noqa: BLE001
                errors.append(exc)

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(2)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], BlenderUnresponsive)
        main_queue.drain()   # discard the orphaned callback

    def test_progress_is_monotonic_and_clamped(self):
        job = Job(kind="test", label="test")
        job.progress(1, 10, 10, 100)
        job.progress(2, 10, 20, 100)
        self.assertEqual(job.snapshot().progress_done, 2)
        self.assertEqual(job.snapshot().bytes_done, 20)
        row = job.snapshot()
        self.assertFalse(row.terminal)
        self.assertEqual(row.state, JobState.QUEUED)


class MainThreadHopTests(unittest.TestCase):
    def setUp(self):
        main_queue.drain()

    def test_the_script_runs_off_main_and_applies_on_main(self):
        """A job body must not be the main thread; ctx.main() must be."""
        seen = {}
        job = Job(kind="test", label="test")

        def script():
            ctx = JobContext(job)
            seen["script_thread"] = threading.current_thread() is threading.main_thread()
            seen["value"] = ctx.main(
                "apply",
                lambda: (threading.current_thread() is threading.main_thread(), 42),
            )

        thread = threading.Thread(target=script)
        thread.start()
        while thread.is_alive():
            main_queue.drain()
        thread.join(2)

        self.assertFalse(seen["script_thread"], "the job script must not run on main")
        self.assertEqual(seen["value"], (True, 42))

    def test_pending_work_keeps_the_timer_alive(self):
        main_queue.install_status(lambda: True, lambda: False)
        self.assertEqual(main_queue.pump_tick(), main_queue.TICK_FAST)
        main_queue.install_status(lambda: False, lambda: False)
        self.assertIsNone(main_queue.pump_tick())


class DedupeTests(unittest.TestCase):
    def test_a_second_submit_returns_the_active_job(self):
        from procedural_compute.core import jobs

        def script(ctx, plan):
            yield ctx.wait(600)
            return "never"

        first = jobs.submit(kind="test.dedupe", label="first", script=script,
                            dedupe_key=("dedupe", 1))
        try:
            second = jobs.submit(kind="test.dedupe", label="second", script=script,
                                 dedupe_key=("dedupe", 1))
            self.assertIs(first, second)
            self.assertEqual(len([row for row in jobs.snapshot()
                                  if row.id == first.id]), 1)
        finally:
            jobs.cancel(first.id)
            for _ in range(100):
                if first.is_terminal:
                    break
                time.sleep(0.01)
            jobs.dismiss(first.id)
            jobs.unregister()


class SettingsConflictTests(unittest.TestCase):
    def _panel(self, **values):
        defaults = dict(project_id="", project_data="", task_name="", task_id="", task_data="")
        defaults.update(values)
        return types.SimpleNamespace(**defaults)

    def _settings(self, **values):
        fields = dict(
            project_id="proj-new", project_data='{"id": 1}',
            task_name="demo", task_id="tid-new", task_data='{"task_id": "tid-new"}',
        )
        fields.update(values)
        return RunSettings(**fields)

    def test_an_empty_panel_is_filled_from_the_job(self):
        panel = self._panel()
        apply_to_scene(self._settings(), panel=panel, base_task_id="", base_project_id="")
        self.assertEqual(panel.project_id, "proj-new")
        self.assertEqual(panel.task_id, "tid-new")
        self.assertEqual(panel.task_name, "demo")

    def test_an_id_typed_while_the_job_ran_is_not_overwritten(self):
        panel = self._panel(task_id="typed-task", project_id="typed-project")
        apply_to_scene(self._settings(), panel=panel, base_task_id="", base_project_id="")
        self.assertEqual(panel.task_id, "typed-task")
        self.assertEqual(panel.project_id, "typed-project")
        self.assertEqual(panel.task_data, "")

    def test_the_jobs_own_task_id_is_applied(self):
        panel = self._panel(task_id="tid-old")
        apply_to_scene(self._settings(task_id="tid-new"), panel=panel,
                       base_task_id="tid-old", base_project_id="")
        self.assertEqual(panel.task_id, "tid-new")


class BlockingRunTests(unittest.TestCase):
    def test_run_blocking_drives_the_same_script(self):
        from procedural_compute.core import jobs

        def script(ctx, plan):
            value = ctx.call("step", lambda: plan * 2)
            yield ctx.wait(0)
            return value

        job = jobs.run_blocking("test.blocking", "blocking", script, 21)
        try:
            self.assertEqual(job.state, JobState.DONE)
            self.assertEqual(job.result, 42)
        finally:
            jobs.dismiss(job.id)


if __name__ == "__main__":
    unittest.main(argv=["test_jobs"])
