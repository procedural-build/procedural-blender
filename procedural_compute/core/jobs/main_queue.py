"""The main-thread pump: results move *into* Blender, never work out of it.

A worker that needs something from ``bpy`` puts a call on ``_MAIN_QUEUE`` and
waits on an event; a single ``bpy.app.timers`` callback drains the queue with
a bounded amount of work per tick. ``bpy`` is imported lazily and only from
functions that must run on Blender's main thread.
"""

from __future__ import annotations

import logging
import queue
import threading
import time

from .job import BlenderUnresponsive, StaleScene

logger = logging.getLogger(__name__)

DEFAULT_MAIN_TIMEOUT = 60.0
TICK_FAST = 0.1
TICK_SLOW = 0.5
_TICK_BUDGET = 0.010

_MAIN_QUEUE = queue.Queue()
_TIMER_REGISTERED = False
_SCENE_EPOCH = 0
_STATUS = {"needs_fast_tick": lambda: False, "active": lambda: False}
_REDRAW_ENABLED = False
_LAST_REDRAW = 0.0
_REDRAW_INTERVAL = 0.25


def current_scene_epoch():
    """The epoch a job compares itself against before touching the scene."""
    return _SCENE_EPOCH


def bump_scene_epoch():
    """Called on ``load_post``; every job from an older scene is now stale."""
    global _SCENE_EPOCH
    _SCENE_EPOCH += 1
    return _SCENE_EPOCH


def install_status(needs_fast_tick, active):
    _STATUS["needs_fast_tick"] = needs_fast_tick
    _STATUS["active"] = active


class _QueuedCall:
    __slots__ = ("job", "fn", "args", "kwargs", "done", "value", "error")

    def __init__(self, job, fn, args, kwargs, wait):
        self.job = job
        self.fn = fn
        self.args = args
        self.kwargs = kwargs
        self.done = threading.Event() if wait else None
        self.value = None
        self.error = None

    def run(self):
        try:
            job = self.job
            if job is not None:
                # Drop work for a job that was cancelled or failed while the
                # call sat in the queue (e.g. after a main-thread timeout).
                if job.cancel.is_set() or job.is_terminal:
                    return
                if job.scene_epoch != _SCENE_EPOCH:
                    raise StaleScene(
                        "The scene was reloaded while job %s was running; "
                        "its result was not applied" % job.label
                    )
            self.value = self.fn(*self.args, **self.kwargs)
        except BaseException as exc:  # never let the timer see an exception
            self.error = exc
        finally:
            if self.done is not None:
                self.done.set()


def post(fn, *args, **kwargs):
    """Queue *fn* for the next tick without waiting for it."""
    _MAIN_QUEUE.put(_QueuedCall(None, fn, args, kwargs, wait=False))


def call_on_main(job, fn, *args, timeout=None, **kwargs):
    """Run *fn* on the main thread and return its value.

    Called from the main thread it executes inline, which is what headless
    and ``run_blocking`` need. A worker only ever waits here, with a timeout,
    so a stuck dialog cannot pin the job forever.
    """
    if threading.current_thread() is threading.main_thread():
        if job is not None and job.scene_epoch != _SCENE_EPOCH:
            raise StaleScene("The scene was reloaded while job %s was running" % job.label)
        return fn(*args, **kwargs)

    call = _QueuedCall(job, fn, args, kwargs, wait=True)
    _MAIN_QUEUE.put(call)
    ensure_pump()
    timeout = DEFAULT_MAIN_TIMEOUT if timeout is None else timeout
    if not call.done.wait(timeout):
        raise BlenderUnresponsive(
            "Blender's main thread did not run the job callback within %d s. "
            "Close any open dialog and retry." % int(timeout)
        )
    if call.error is not None:
        raise call.error
    return call.value


def drain(budget=_TICK_BUDGET):
    """Run queued callbacks for at most *budget* seconds."""
    deadline = time.monotonic() + budget
    ran = 0
    while time.monotonic() < deadline:
        try:
            call = _MAIN_QUEUE.get_nowait()
        except queue.Empty:
            break
        call.run()
        ran += 1
    return ran


def pending():
    return not _MAIN_QUEUE.empty()


def pump_tick():
    """The ``bpy.app.timers`` callback. Never raises, and never returns
    ``None`` while a job still needs the main thread.

    Returning ``None`` makes Blender unregister the timer, so the registered
    flag is cleared here; ``ensure_pump()`` re-registers it on the next
    submit.
    """
    global _TIMER_REGISTERED
    try:
        drain()
        if _STATUS["needs_fast_tick"]() or pending():
            return TICK_FAST
        if _STATUS["active"]():
            return TICK_SLOW
        _TIMER_REGISTERED = False
        return None
    except BaseException:
        logger.exception("job pump failed")
        return TICK_SLOW


def ensure_pump():
    """Make sure the pump is registered. Main thread only."""
    global _TIMER_REGISTERED
    if threading.current_thread() is not threading.main_thread():
        return False
    try:
        import bpy
    except ImportError:
        return False
    timers = getattr(getattr(bpy, "app", None), "timers", None)
    if timers is None:
        return False
    try:
        if not timers.is_registered(pump_tick):
            timers.register(pump_tick, first_interval=0.0, persistent=True)
    except Exception:
        logger.exception("Could not register the job pump")
        return False
    _TIMER_REGISTERED = True
    return True


def stop_pump():
    global _TIMER_REGISTERED
    if not _TIMER_REGISTERED:
        return
    try:
        import bpy
        timers = getattr(getattr(bpy, "app", None), "timers", None)
        if timers is not None and timers.is_registered(pump_tick):
            timers.unregister(pump_tick)
    except Exception:
        logger.exception("Could not unregister the job pump")
    _TIMER_REGISTERED = False


def set_redraw_enabled(enabled):
    global _REDRAW_ENABLED
    _REDRAW_ENABLED = bool(enabled)


def request_redraw(force=False):
    """Ask Blender to redraw the properties panels, throttled."""
    global _LAST_REDRAW
    if not _REDRAW_ENABLED:
        return
    now = time.monotonic()
    if not force and now - _LAST_REDRAW < _REDRAW_INTERVAL:
        return
    _LAST_REDRAW = now
    if threading.current_thread() is threading.main_thread():
        redraw()
    else:
        post(redraw)


def redraw():
    """Tag every properties area for a redraw. Main thread only."""
    try:
        import bpy
        window_manager = getattr(bpy.context, "window_manager", None)
        if window_manager is None:
            return
        for window in window_manager.windows:
            for area in window.screen.areas:
                if area.type in {"PROPERTIES", "VIEW_3D"}:
                    area.tag_redraw()
    except Exception:
        logger.debug("Could not redraw after a job update", exc_info=True)
