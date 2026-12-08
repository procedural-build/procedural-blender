"""Gateway capabilities, read once per session and cached.

A missing key is ``False`` so an older gateway keeps working: the bulk and
archive paths degrade to the per-file calls they replace.
"""

from __future__ import annotations

import logging
import threading

from ..utils.compute import view

logger = logging.getLogger(__name__)

KNOWN = (
    "file_tree",
    "file_bulk_delete",
    "file_import",
    "file_upload_url",
    "archive_upload",
    "archive_download",
)

_DEFAULTS = {name: False for name in KNOWN}
_cache = None
_lock = threading.Lock()


def reset():
    """Forget the cached map (tests and an explicit reconnect)."""
    global _cache
    with _lock:
        _cache = None


def read():
    """Fetch ``GET /v1/meta/capabilities`` and normalise it to booleans."""
    body = view._user().request("GET", "/v1/meta/capabilities")
    found = dict(_DEFAULTS)
    if isinstance(body, dict):
        for name in KNOWN:
            found[name] = bool(body.get(name, False))
    return found


def capabilities(force=False):
    global _cache
    with _lock:
        if _cache is not None and not force:
            return dict(_cache)
    try:
        found = read()
    except Exception as exc:
        logger.info("Gateway capabilities unavailable (%s); using per-file calls", exc)
        found = dict(_DEFAULTS)
    with _lock:
        _cache = found
    return dict(found)


def has(name, force=False):
    return bool(capabilities(force=force).get(name, False))
