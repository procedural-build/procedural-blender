"""Non-blocking job runner for the Procedural Compute add-on.

``submit()`` is the only entry point a button needs: it validates nothing and
returns immediately. A control thread runs the gateway calls and parks the job
in a wake-up heap while it waits; a ``bpy.app.timers`` pump applies results on
Blender's main thread.
"""

from __future__ import annotations

import atexit
import logging
import threading
import time

from . import capabilities, main_queue, transfer
from .job import (
    BlenderUnresponsive,
    Job,
    JobCancelled,
    JobContext,
    JobError,
    JobSnapshot,
    JobState,
    JobTimeout,
    StaleScene,
    TaskBusy,
    TransferError,
    Wait,
)
from .runner import Runner
from .settings import RunSettings, apply_to_scene, from_scene

logger = logging.getLogger(__name__)

TERMINAL_TTL = 10 * 60.0
MAX_TERMINAL_ROWS = 20

_registry = {}
_lock = threading.RLock()
_runner = Runner()
_terminal_ttl = TERMINAL_TTL
_resume_hooks = []
_load_handler = None
_registered = False


# -- scene identity --------------------------------------------------------

def scene_epoch():
    return main_queue.current_scene_epoch()


def write_key(epoch=None):
    """The dedupe key every mutating CFD job shares."""
    return ("cfd.write", scene_epoch() if epoch is None else epoch)


# -- submission ------------------------------------------------------------

def _wrap_user(script, user):
    """Give the script its own ``User`` clone on the control thread."""

    def runner(ctx, plan):
        from ..utils.compute.context import clear_thread_user, set_thread_user

        if user is not None:
            set_thread_user(user)
        try:
            result = script(ctx, plan)
            if hasattr(result, "__next__"):
                return (yield from result)
            return result
        finally:
            clear_thread_user()

    return runner


def _merge_session(user):
    """Copy a job's refreshed tokens back into the live session."""
    if user is None:
        return
    try:
        from ..utils.secrets import merge_session
        merge_session(user)
    except Exception:
        logger.exception("Could not merge the job's session tokens")


def _safe(fn, value):
    if fn is None:
        return
    try:
        fn(value)
    except BaseException:
        logger.exception("Job completion callback failed")


def _first_thread_check():
    if threading.current_thread() is not threading.main_thread():
        raise RuntimeError("jobs.submit() may only be called on Blender's main thread")


def _prune():
    now = time.monotonic()
    with _lock:
        finished = sorted(
            (job for job in _registry.values() if job.is_terminal),
            key=lambda job: job.finished_at or job.updated_at,
        )
        expired = [
            job for job in finished
            if now - (job.finished_at or job.updated_at) > _terminal_ttl
        ]
        for job in expired:
            _registry.pop(job.id, None)
        finished = [job for job in finished if job.id in _registry]
        if len(finished) > MAX_TERMINAL_ROWS:
            for job in finished[:-MAX_TERMINAL_ROWS]:
                _registry.pop(job.id, None)


def submit(*, kind, label, script, plan=None, dedupe_key=None,
           on_done=None, on_error=None, user=None, epoch=None):
    """Create and start a job. Call on the main thread only.

    Deduplicates by *dedupe_key* (default: ``(kind, scene_epoch)``); a second
    press returns the active job instead of starting a second run.
    """
    _first_thread_check()
    epoch = scene_epoch() if epoch is None else int(epoch)
    key = dedupe_key if dedupe_key is not None else (kind, epoch)

    _prune()
    with _lock:
        for job in _registry.values():
            if not job.is_terminal and job.dedupe_key == key:
                job.log("already running; reusing this job")
                main_queue.request_redraw(force=True)
                return job

    import bpy

    job = Job(
        kind=kind,
        label=label,
        plan=plan,
        scene_file=getattr(bpy.data, "filepath", "") or "",
        scene_epoch=epoch,
        dedupe_key=key,
        user=user,
        on_done=on_done,
        on_error=on_error,
    )
    if user is not None:
        job.on_done = lambda value: (_merge_session(user), _safe(on_done, value))
        job.on_error = lambda error: (_merge_session(user), _safe(on_error, error))
    job.iter = _wrap_user(script, user)(JobContext(job), plan)

    with _lock:
        _registry[job.id] = job
    main_queue.install_status(_runner.needs_fast_tick, _runner.active)
    main_queue.ensure_pump()
    job.log("submitted")
    _runner.start()
    _runner.submit(job)
    main_queue.request_redraw(force=True)
    return job


def run_blocking(kind, label, script, plan=None, *, on_done=None, on_error=None, user=None):
    """Run a job to completion on the calling thread.

    This is the headless entry point: there is no timer to drive the pump, so
    ``ctx.main()`` runs inline and waits sleep for real.
    """
    job = Job(kind=kind, label=label, plan=plan, scene_epoch=scene_epoch(),
              user=user, on_done=on_done, on_error=on_error)
    job.iter = _wrap_user(script, user)(JobContext(job), plan)
    with _lock:
        _registry[job.id] = job
    try:
        value = _drive(job.iter)
    except JobCancelled:
        job.mark_cancelled()
        return job
    except BaseException as exc:
        job.fail(exc)
        _merge_session(user)
        _safe(on_error, exc)
        return job
    job.result = value
    job.set_state(JobState.APPLYING)
    _merge_session(user)
    _safe(on_done, value)
    job.finish(value)
    return job


def _drive(iterator):
    while True:
        try:
            yielded = next(iterator)
        except StopIteration as stop:
            return stop.value
        if isinstance(yielded, Wait):
            time.sleep(yielded.seconds)


# -- cancellation and inspection ------------------------------------------

def get(job_id):
    with _lock:
        return _registry.get(job_id)


def cancel(job_id, *, server=False):
    """Stop following a job; optionally ask the gateway to cancel the task."""
    job = get(job_id)
    if job is None:
        return None
    job.cancel.set()
    job.log("cancel requested")
    _runner.wake()
    main_queue.request_redraw(force=True)
    if server and job.task_id:
        _submit_server_cancel(job)
    return job


def _submit_server_cancel(job):
    def script(ctx, task_id):
        from ..utils.compute import view
        ctx.call("cancelling task on the server", view.cancel_task, task_id)
        return {"cancelled": task_id}

    try:
        submit(
            kind="cfd.cancel",
            label="Cancel task %s" % job.task_id,
            script=script,
            plan=job.task_id,
            dedupe_key=("cfd.cancel", job.task_id),
            user=job.user,
        )
    except Exception:
        logger.exception("Could not submit the server-side cancel")


def dismiss(job_id):
    with _lock:
        _registry.pop(job_id, None)
    main_queue.request_redraw(force=True)


def snapshot():
    """Copy of the visible job rows; safe to call from a panel draw."""
    _prune()
    with _lock:
        rows = [job.snapshot() for job in _registry.values()]
    rows.sort(key=lambda row: row.created_at)
    return rows


def active(kind=None):
    with _lock:
        return any(
            not job.is_terminal and (kind is None or job.kind == kind)
            for job in _registry.values()
        )


def mutating_active(epoch=None):
    """True while a mutating CFD job holds the scene."""
    key = write_key(epoch)
    with _lock:
        return any(
            not job.is_terminal and job.dedupe_key == key
            for job in _registry.values()
        )


def set_terminal_ttl(seconds):
    global _terminal_ttl
    _terminal_ttl = max(0.0, float(seconds))


# -- scene loads and shutdown ---------------------------------------------

def add_resume_hook(fn):
    """Run *fn(scene)* on the main thread after a file load."""
    if fn not in _resume_hooks:
        _resume_hooks.append(fn)


def remove_resume_hook(fn):
    if fn in _resume_hooks:
        _resume_hooks.remove(fn)


def _on_load_post(*_args):
    try:
        epoch = main_queue.bump_scene_epoch()
        with _lock:
            stale = [
                job for job in _registry.values()
                if not job.is_terminal and job.scene_epoch != epoch
            ]
        for job in stale:
            job.log("the scene was reloaded; stopping this job", level="warning")
            job.cancel.set()
        _runner.wake()
        main_queue.install_status(_runner.needs_fast_tick, _runner.active)
        main_queue.ensure_pump()
        if _resume_hooks:
            import bpy
            scene = getattr(bpy.context, "scene", None)
            if scene is not None:
                for hook in list(_resume_hooks):
                    try:
                        hook(scene)
                    except BaseException:
                        logger.exception("Job resume hook failed")
    except BaseException:
        logger.exception("Job load_post handler failed")


def _on_exit():
    with _lock:
        jobs = list(_registry.values())
    for job in jobs:
        job.cancel.set()
    _runner.wake()
    _runner.stop(timeout=1.0)


def register():
    """Hook load_post, atexit and the pump; called from ``core.register()``."""
    global _load_handler, _registered
    main_queue.install_status(_runner.needs_fast_tick, _runner.active)
    main_queue.set_redraw_enabled(True)
    if _registered:
        main_queue.ensure_pump()
        return
    try:
        import bpy
        from bpy.app.handlers import persistent

        _load_handler = persistent(_on_load_post)
        if _load_handler not in bpy.app.handlers.load_post:
            bpy.app.handlers.load_post.append(_load_handler)
        atexit.register(_on_exit)
    except ImportError:
        logger.debug("bpy is not available; the job pump is not registered")
    _registered = True


def unregister():
    """Cancel every job, stop the control thread and unregister the timer."""
    global _load_handler, _registered
    with _lock:
        jobs = list(_registry.values())
    for job in jobs:
        job.cancel.set()
    _runner.wake()
    _runner.stop(timeout=2.0)
    main_queue.stop_pump()
    main_queue.set_redraw_enabled(False)
    if _load_handler is not None:
        try:
            import bpy
            if _load_handler in bpy.app.handlers.load_post:
                bpy.app.handlers.load_post.remove(_load_handler)
        except Exception:
            logger.exception("Could not remove the job load_post handler")
        _load_handler = None
    try:
        atexit.unregister(_on_exit)
    except Exception:
        pass
    with _lock:
        _registry.clear()
    capabilities.reset()
    _registered = False


__all__ = [
    "BlenderUnresponsive", "Job", "JobCancelled", "JobContext", "JobError",
    "JobSnapshot", "JobState", "JobTimeout", "RunSettings", "StaleScene",
    "TaskBusy", "TransferError", "Wait",
    "active", "add_resume_hook", "apply_to_scene", "cancel", "capabilities",
    "dismiss", "from_scene", "get", "main_queue", "mutating_active", "register",
    "remove_resume_hook", "run_blocking", "scene_epoch", "set_terminal_ttl",
    "snapshot", "submit", "transfer", "unregister", "write_key",
]
