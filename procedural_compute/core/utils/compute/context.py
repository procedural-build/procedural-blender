"""Which ``User`` a request runs as.

The main thread reads the Authentication panel through ``sync_user``. A job
runs on the control thread with its own ``User`` clone, set through
``set_thread_user``; a worker that forgets it fails instead of touching
``bpy``.
"""

from __future__ import annotations

import threading

_local = threading.local()


def current_user():
    """The request user for this thread."""
    user = getattr(_local, "user", None)
    if user is not None:
        return user
    if threading.current_thread() is not threading.main_thread():
        raise RuntimeError(
            "No request user on this worker thread. Jobs must call "
            "set_thread_user() before making gateway requests."
        )
    from ..secrets import sync_user
    return sync_user(login=True)


def set_thread_user(user):
    _local.user = user
    return user


def clear_thread_user():
    _local.user = None


def thread_user():
    return getattr(_local, "user", None)
