"""Job records, the job state machine, and the context a script talks to.

A job is a generator function. It may block on HTTP as much as it likes; it
never sleeps, it yields :class:`Wait` and is parked in the runner's wake-up
heap. Everything here is plain Python: no module in this package imports
``bpy`` at import time.
"""

from __future__ import annotations

import logging
import threading
import time
import traceback
import uuid
from collections import deque
from enum import Enum

from ..utils.compute.exceptions import TaskBusy

logger = logging.getLogger(__name__)


class JobState(str, Enum):
    QUEUED = "QUEUED"        # accepted, not started
    RUNNING = "RUNNING"      # a step is executing on the control thread
    WAITING = "WAITING"      # parked in the wake-up heap (server run, retry)
    APPLYING = "APPLYING"    # network done, main-thread commits pending
    DONE = "DONE"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


TERMINAL_STATES = frozenset({JobState.DONE, JobState.FAILED, JobState.CANCELLED})


class JobError(Exception):
    """A job failed for a reason the panel can explain."""

    code = "unexpected"


class JobCancelled(JobError):
    code = "cancelled"


class JobTimeout(JobError):
    code = "job_timeout"


class BlenderUnresponsive(JobError):
    code = "blender_unresponsive"


class StaleScene(JobError):
    code = "stale_scene"


class TransferError(JobError):
    """Some files of a bulk transfer failed."""

    code = "transfer_failed"

    def __init__(self, message, done=0, failed=0, paths=()):
        self.done = int(done)
        self.failed = int(failed)
        self.paths = list(paths)
        super().__init__(message)


class Wait:
    """Yielded by a job script to park the job without holding a thread."""

    __slots__ = ("seconds",)

    def __init__(self, seconds):
        self.seconds = max(0.0, float(seconds))

    def __repr__(self):  # pragma: no cover - debugging aid
        return "Wait(%.2f)" % self.seconds


class JobSnapshot:
    """A copy of a job row, safe to read from a panel draw."""

    __slots__ = (
        "id", "kind", "label", "state", "phase", "detail", "task_id",
        "progress_done", "progress_total", "bytes_done", "bytes_total",
        "error", "error_code", "created_at", "updated_at", "finished_at",
        "events",
    )

    def __init__(self, job):
        for name in self.__slots__:
            setattr(self, name, getattr(job, name))
        self.events = list(job.events)

    @property
    def terminal(self):
        return self.state in TERMINAL_STATES

    @property
    def elapsed(self):
        end = self.finished_at or time.monotonic()
        return max(0.0, end - self.created_at)

    def matches(self, other):
        """True when two snapshots would draw the same row."""
        return all(getattr(self, name) == getattr(other, name) for name in (
            "state", "phase", "detail", "progress_done", "progress_total",
            "bytes_done", "bytes_total", "error",
        ))

    def __repr__(self):  # pragma: no cover - debugging aid
        return "JobSnapshot(%s %s %s)" % (self.id[:8], self.kind, self.state)


class Job:
    """One unit of background work. Only the main thread creates one."""

    def __init__(self, *, kind, label, plan=None, scene_file="", scene_epoch=0,
                 dedupe_key=None, user=None, on_done=None, on_error=None):
        self.id = uuid.uuid4().hex
        self.kind = kind
        self.label = label
        self.plan = plan
        self.scene_file = scene_file or ""
        self.scene_epoch = int(scene_epoch or 0)
        self.dedupe_key = dedupe_key if dedupe_key is not None else (kind, self.scene_epoch)
        self.user = user
        self.on_done = on_done
        self.on_error = on_error

        self.state = JobState.QUEUED
        self.phase = "queued"
        self.detail = ""
        self.task_id = ""
        self.progress_done = 0
        self.progress_total = 0
        self.bytes_done = 0
        self.bytes_total = 0
        self.error = ""
        self.error_code = ""
        self.created_at = time.monotonic()
        self.updated_at = self.created_at
        self.finished_at = None
        self.result = None
        self.events = deque(maxlen=200)

        self.cancel = threading.Event()
        self.iter = None
        self._lock = threading.RLock()

    # -- reads -------------------------------------------------------------

    @property
    def is_terminal(self):
        return self.state in TERMINAL_STATES

    def snapshot(self):
        with self._lock:
            return JobSnapshot(self)

    # -- writes ------------------------------------------------------------

    def _touch(self):
        self.updated_at = time.monotonic()
        try:
            from . import main_queue
            main_queue.request_redraw()
        except Exception:
            pass

    def set_state(self, state):
        with self._lock:
            if self.is_terminal:
                return
            self.state = JobState(state)
            self._touch()

    def set_phase(self, text, detail=None):
        with self._lock:
            self.phase = str(text or "")
            if detail is not None:
                self.detail = str(detail)
            self._touch()

    def set_detail(self, detail):
        with self._lock:
            self.detail = str(detail or "")
            self._touch()

    def set_task_id(self, task_id):
        with self._lock:
            self.task_id = str(task_id or "")
            self._touch()

    def progress(self, done, total=None, bytes_done=None, bytes_total=None):
        with self._lock:
            self.progress_done = max(int(done or 0), 0)
            if total is not None:
                self.progress_total = max(int(total), 0)
            if bytes_done is not None:
                self.bytes_done = max(int(bytes_done), 0)
            if bytes_total is not None:
                self.bytes_total = max(int(bytes_total), 0)
            self._touch()

    def log(self, message, level="info"):
        message = str(message)
        with self._lock:
            self.events.append((time.time(), level, message))
            self._touch()
        prefix = "job=%s %s%s" % (
            self.id[:8], self.kind, (" task=%s" % self.task_id) if self.task_id else ""
        )
        getattr(logger, level if level in ("debug", "info", "warning", "error") else "info")(
            "%s %s", prefix, message
        )

    def check_cancel(self):
        if self.cancel.is_set():
            raise JobCancelled("Job %s was cancelled" % self.label)

    # -- terminal transitions ---------------------------------------------

    def finish(self, value):
        with self._lock:
            if self.is_terminal:
                return
            self.result = value
            self.state = JobState.DONE
            self.error = ""
            self.error_code = ""
            self.finished_at = time.monotonic()
            self._touch()

    def fail(self, exc):
        with self._lock:
            if self.is_terminal:
                return
            self.error = str(exc) or exc.__class__.__name__
            self.error_code = getattr(exc, "code", "unexpected")
            self.state = JobState.FAILED
            self.finished_at = time.monotonic()
            self._touch()
            if self.error_code == "unexpected":
                self.events.append((time.time(), "error", traceback.format_exc()))

    def mark_cancelled(self):
        with self._lock:
            if self.is_terminal:
                return
            self.state = JobState.CANCELLED
            self.error = ""
            self.error_code = ""
            self.finished_at = time.monotonic()
            self._touch()

    def __repr__(self):  # pragma: no cover - debugging aid
        return "Job(%s %s %s)" % (self.id[:8], self.kind, self.state)


class JobContext:
    """What a job script is given: its job, progress reporting and waits."""

    def __init__(self, job):
        self.job = job
        self._clock = time.monotonic

    # -- reporting ---------------------------------------------------------

    def phase(self, text, **detail):
        self.job.set_phase(text, detail.get("detail"))

    def log(self, message, level="info"):
        self.job.log(message, level)

    def progress(self, done, total=None, bytes_done=None, bytes_total=None):
        self.job.progress(done, total, bytes_done, bytes_total)

    def check_cancel(self):
        self.job.check_cancel()

    # -- steps -------------------------------------------------------------

    def call(self, phase, fn, *args, **kwargs):
        """Run a blocking, bpy-free step on the control thread."""
        self.check_cancel()
        self.phase(phase)
        return fn(*args, **kwargs)

    def main(self, phase, fn, *args, **kwargs):
        """Run *fn* on Blender's main thread and return its value."""
        from .main_queue import call_on_main

        self.check_cancel()
        self.phase(phase)
        previous = self.job.state
        if previous is JobState.RUNNING:
            self.job.set_state(JobState.APPLYING)
        try:
            return call_on_main(self.job, fn, *args, **kwargs)
        finally:
            if not self.job.is_terminal and previous is JobState.RUNNING:
                self.job.set_state(JobState.RUNNING)

    # -- waits -------------------------------------------------------------

    def wait(self, seconds):
        return Wait(seconds)

    def await_terminal(self, task_id, timeout):
        """Yield until *task_id* reaches a terminal status; return the task."""
        from ..utils.compute.view import is_terminal, poll_task

        self.job.set_task_id(task_id)
        deadline = self._clock() + max(0.0, float(timeout))
        delay = 2.0
        while True:
            task = self.call("checking task", poll_task, task_id)
            if task is not None:
                status = str(task.get("status") or "")
                self.job.set_detail(status)
                if is_terminal(task):
                    return task
            now = self._clock()
            if now >= deadline:
                raise JobTimeout(
                    "Task %s did not finish within %s minutes (status %s). "
                    "The run continues on the server."
                    % (task_id, int(timeout / 60), (task or {}).get("status") or "unknown")
                )
            yield Wait(min(max(0.05, delay), max(0.05, deadline - now)))
            delay = min(delay * 1.5, 20.0)
