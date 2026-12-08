"""The control thread: one job at a time, long waits parked in a heap.

Nothing here touches ``bpy``. A job that is waiting on a server run is not
occupying a thread: it sits in ``_waiters`` until its deadline, then takes
one generator step.
"""

from __future__ import annotations

import heapq
import itertools
import logging
import threading
import time
from collections import deque

from . import main_queue
from .job import JobCancelled, JobState, Wait

logger = logging.getLogger(__name__)


class Runner:
    """Runs job generators on one control thread."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._cv = threading.Condition()
        self._waiters = []          # heap of (due, seq, job)
        self._ready = deque()
        self._submitted = deque()
        self._seq = itertools.count()
        self._running = False
        self._thread = None
        self._busy = 0              # jobs currently being advanced

    # -- lifecycle ---------------------------------------------------------

    def start(self):
        with self._cv:
            if self._thread is not None and self._thread.is_alive():
                return
            self._running = True
            self._thread = threading.Thread(
                target=self._loop, name="procedural-compute-jobs", daemon=True
            )
            self._thread.start()

    def stop(self, timeout=2.0):
        with self._cv:
            self._running = False
            self._cv.notify_all()
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout)

    # -- submission and cancellation ---------------------------------------

    def submit(self, job):
        """Queue a job. The owner decides whether to start the thread.

        ``jobs.submit()`` starts it; tests drive ``tick()`` on the calling
        thread instead, with a fake clock.
        """
        with self._cv:
            self._submitted.append(job)
            self._cv.notify()

    def wake(self):
        with self._cv:
            self._cv.notify_all()

    # -- status for the pump ----------------------------------------------

    def active(self):
        with self._cv:
            return bool(self._waiters or self._ready or self._submitted or self._busy)

    def needs_fast_tick(self):
        with self._cv:
            if self._ready or self._submitted:
                return True
            if not self._waiters:
                return False
            return self._waiters[0][0] - self._clock() <= 0.25

    # -- the loop ----------------------------------------------------------

    def _loop(self):
        while True:
            with self._cv:
                if not self._running and not self._submitted and not self._ready:
                    break
                if not self._pick(self._clock()):
                    timeout = None
                    if self._waiters:
                        timeout = max(0.01, self._waiters[0][0] - self._clock())
                    self._cv.wait(timeout)
                    continue
                job = self._ready.popleft()
                self._busy += 1
            try:
                self._advance(job)
            finally:
                with self._cv:
                    self._busy -= 1
                    self._cv.notify_all()

    def _pick(self, now):
        """Move every due or cancelled job to the ready queue."""
        if self._waiters:
            still_waiting = []
            for due, seq, job in self._waiters:
                if due <= now or job.cancel.is_set():
                    self._ready.append(job)
                else:
                    still_waiting.append((due, seq, job))
            if len(still_waiting) != len(self._waiters):
                heapq.heapify(still_waiting)
            self._waiters = still_waiting
        while self._submitted:
            self._ready.append(self._submitted.popleft())
        return bool(self._ready)

    def tick(self, now=None):
        """Advance at most one job on the calling thread.

        This is the deterministic entry point tests use with a fake clock; the
        real loop calls the same code on its own thread.
        """
        with self._cv:
            if not self._pick(self._clock() if now is None else now):
                return False
            job = self._ready.popleft()
            self._busy += 1
        try:
            self._advance(job)
        finally:
            with self._cv:
                self._busy -= 1
                self._cv.notify_all()
        return True

    def _advance(self, job):
        if job.iter is None:
            return
        if job.cancel.is_set():
            job.mark_cancelled()
            self._finish(job, cancelled=True)
            return
        job.set_state(JobState.RUNNING)
        try:
            yielded = next(job.iter)
        except StopIteration as stop:
            job.result = stop.value
            job.set_state(JobState.APPLYING)
            self._finish(job, value=stop.value)
            return
        except JobCancelled:
            job.mark_cancelled()
            self._finish(job, cancelled=True)
            return
        except BaseException as exc:
            job.fail(exc)
            self._finish(job, error=exc)
            return
        if isinstance(yielded, Wait):
            job.set_state(JobState.WAITING)
            with self._cv:
                heapq.heappush(
                    self._waiters,
                    (self._clock() + yielded.seconds, next(self._seq), job),
                )
                self._cv.notify()
        else:
            # A script that yields anything else is immediately re-ready.
            with self._cv:
                self._ready.append(job)
                self._cv.notify()

    def _finish(self, job, value=None, error=None, cancelled=False):
        """Hand the terminal transition to the main thread, then retire."""

        def commit():
            if job.scene_epoch != main_queue.current_scene_epoch():
                job.mark_cancelled()
                return
            if cancelled:
                job.mark_cancelled()
            elif error is not None:
                job.fail(error)
                if job.on_error is not None:
                    _safe_call(job.on_error, error)
            else:
                job.finish(value)
                if job.on_done is not None:
                    _safe_call(job.on_done, value)
            main_queue.request_redraw(force=True)

        main_queue.post(commit)


def _safe_call(fn, value):
    try:
        fn(value)
    except BaseException:
        logger.exception("Job completion callback failed")
