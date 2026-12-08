"""One file-transfer engine for uploads, downloads, listings and deletes.

Every function here is a generator script fragment: it keeps at most
``concurrency`` requests in flight with a small pool, yields ``Wait`` while
work is outstanding, and reports progress through the job context. It never
touches ``bpy`` and never blocks the control thread for longer than one
short pool wait.
"""

from __future__ import annotations

import io
import logging
import os
import random
import tempfile
import time
import zipfile
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field

from ..utils.compute import view
from ..utils.compute.exceptions import RequestError
from . import capabilities
from .job import JobCancelled, TransferError

logger = logging.getLogger(__name__)

DEFAULT_CONCURRENCY = 4
DOWNLOAD_CONCURRENCY = 2
CHUNK_PATHS = 1000
POOL_WAIT = 0.05

RETRY_ATTEMPTS = 4
RETRY_BASE = 0.5
RETRY_MAX = 30.0
RETRY_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
RETRY_SLEEP = time.sleep


@dataclass(frozen=True)
class TransferItem:
    path: str
    size: int = 0
    kind: str = "file"
    payload: object = None   # bytes/str/file, prepared on the main thread
    source: str = ""         # local path read by a worker (large files)
    sha256: str = ""


@dataclass
class TransferReport:
    done: int = 0
    failed: int = 0
    skipped: int = 0
    bytes: int = 0
    failures: list = field(default_factory=list)


@dataclass
class DeleteReport:
    done: int = 0
    failed: int = 0
    freed_bytes: int = 0
    failures: list = field(default_factory=list)


@dataclass
class ImportReport:
    imported: int = 0
    files: int = 0
    bytes: int = 0
    skipped: int = 0
    response: dict = field(default_factory=dict)


# -- small helpers ---------------------------------------------------------

def item_size(item):
    if item.size:
        return int(item.size)
    if item.source:
        try:
            return os.path.getsize(item.source)
        except OSError:
            return 0
    payload = item.payload
    if payload is None:
        return 0
    try:
        return len(payload)
    except TypeError:
        pass
    if hasattr(payload, "seek") and hasattr(payload, "tell"):
        position = payload.tell()
        payload.seek(0, io.SEEK_END)
        size = payload.tell()
        payload.seek(position)
        return size
    return 0


def human_bytes(size):
    value = float(max(0, size))
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return "%.1f %s" % (value, unit) if unit != "B" else "%d B" % value
        value /= 1024


def _read_bytes(item):
    """Materialise an item's payload on the calling (worker) thread."""
    if item.payload is not None:
        if isinstance(item.payload, str):
            return item.payload.encode("utf-8")
        if isinstance(item.payload, (bytes, bytearray)):
            return bytes(item.payload)
        return item.payload.read()
    if item.source:
        with open(item.source, "rb") as handle:
            return handle.read()
    return b""


def _backoff(attempt, error=None):
    retry_after = getattr(error, "retry_after", None)
    if retry_after is not None:
        try:
            return min(RETRY_MAX, max(0.0, float(retry_after)))
        except (TypeError, ValueError):
            pass
    delay = min(RETRY_MAX, RETRY_BASE * (2 ** attempt))
    return delay + random.uniform(0, delay * 0.1)


def with_retries(fn):
    """Call *fn*, retrying transient gateway and socket failures with backoff."""
    for attempt in range(RETRY_ATTEMPTS):
        try:
            return fn()
        except RequestError as exc:
            if exc.status_code not in RETRY_STATUSES or attempt == RETRY_ATTEMPTS - 1:
                raise
            RETRY_SLEEP(_backoff(attempt, exc))
        except (TimeoutError, OSError):
            if attempt == RETRY_ATTEMPTS - 1:
                raise
            RETRY_SLEEP(_backoff(attempt))
    raise AssertionError("unreachable")


def _name(value):
    if isinstance(value, dict):
        return str(value.get("path") or value.get("file") or "")
    return str(value or "")


def _to_items(entries):
    items = []
    for entry in entries or []:
        if isinstance(entry, TransferItem):
            items.append(entry)
            continue
        if not isinstance(entry, dict):
            continue
        path = str(entry.get("path") or entry.get("file") or "")
        if not path:
            continue
        items.append(TransferItem(
            path=path,
            size=int(entry.get("size") or 0),
            kind=str(entry.get("kind") or "file"),
        ))
    return items


def _chunks(values, size):
    for start in range(0, len(values), size):
        yield values[start:start + size]


# -- upload ---------------------------------------------------------------

def _send_one(task_id, item):
    """Runs on a pool thread: read the payload, pick a transport, retry."""
    handle = None
    try:
        if item.payload is None and item.source:
            handle = open(item.source, "rb")
            payload = handle
        else:
            payload = item.payload
            if isinstance(payload, str):
                payload = payload.encode("utf-8")
        size = item_size(item)
        return with_retries(
            lambda: view.upload_file(task_id, item.path, payload, size=size)
        )
    finally:
        if handle is not None:
            handle.close()


def _remote_sizes(ctx, task_id, items):
    """Existing task files, keyed by path, from one bulk (or many) listings."""
    wanted = {item.path for item in items}
    try:
        listed = yield from list_tree(ctx, task_id)
    except Exception as exc:
        ctx.log("Could not list the task to skip unchanged files: %s" % exc, level="warning")
        return {}
    return {
        item.path: item.size
        for item in listed
        if item.kind != "dir" and item.path in wanted
    }


def upload_files(ctx, task_id, items, concurrency=DEFAULT_CONCURRENCY,
                 skip_unchanged=False, remote_sizes=None):
    """Upload *items* with bounded concurrency. Returns a report."""
    items = [item for item in items if item and item.path]
    report = TransferReport()
    if not items:
        return report

    if skip_unchanged:
        sizes = remote_sizes
        if sizes is None:
            sizes = yield from _remote_sizes(ctx, task_id, items)
        kept = [item for item in items if sizes.get(item.path) == item_size(item)]
        if kept:
            report.skipped = len(kept)
            items = [item for item in items if item not in kept]
            ctx.log("Skipping %d unchanged file(s)" % report.skipped)

    total = len(items)
    total_bytes = sum(item_size(item) for item in items)
    sent = 0
    pending = {}
    halted = False
    iterator = iter(items)

    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="cfd-upload") as pool:
        while True:
            while not halted and len(pending) < concurrency:
                item = next(iterator, None)
                if item is None:
                    break
                ctx.check_cancel()
                pending[pool.submit(_send_one, task_id, item)] = item
            if not pending:
                break
            finished, _ = wait(pending, timeout=POOL_WAIT, return_when=FIRST_COMPLETED)
            for future in finished:
                item = pending.pop(future)
                try:
                    future.result()
                    report.done += 1
                    sent += item_size(item)
                except JobCancelled:
                    raise
                except Exception as error:
                    report.failed += 1
                    report.failures.append((item.path, str(error)))
                    ctx.log("upload failed: %s: %s" % (item.path, error), level="error")
                    halted = True   # a quota or auth error will hit the rest
            ctx.progress(report.done + report.failed, total, sent, total_bytes)
            yield ctx.wait(0.02)

    report.bytes = sent
    if report.failed:
        raise TransferError(
            "%d of %d files failed; see the log (%s)"
            % (report.failed, total, ", ".join(path for path, _ in report.failures[:5])),
            done=report.done,
            failed=report.failed,
            paths=[path for path, _ in report.failures],
        )
    return report


ARCHIVE_PATH = "uploads/case.zip"


def upload_items(ctx, task_id, items, archive_path=ARCHIVE_PATH, concurrency=DEFAULT_CONCURRENCY,
                 skip_unchanged=False, remote_sizes=None):
    """Upload a payload set, as one archive when the gateway supports it.

    A single zip is four calls (upload-url, PUT, import, files-ready) instead
    of one per file; without the capability the same items go through the
    parallel per-file path.
    """
    items = [item for item in items if item and item.path]
    if not items:
        return TransferReport()
    if (len(items) > 1 and archive_path
            and capabilities.has("archive_upload")
            and capabilities.has("file_upload_url")):
        try:
            report = yield from upload_archive(ctx, task_id, archive_path, items)
            return TransferReport(
                done=report.files or len(items),
                bytes=sum(item_size(item) for item in items),
            )
        except (JobCancelled, TransferError):
            raise
        except Exception as error:
            ctx.log(
                "The archive upload failed (%s); sending the files one by one" % error,
                level="warning",
            )
    return (yield from upload_files(
        ctx, task_id, items, concurrency=concurrency,
        skip_unchanged=skip_unchanged, remote_sizes=remote_sizes,
    ))


# -- download -------------------------------------------------------------

def _default_reader(task_id, item):
    response = view.get_task_file(task_id, item.path)
    data = getattr(response, "read_content", None)
    if data is None:
        data = response
    if isinstance(data, (bytes, bytearray)):
        data = data.decode("utf-8", errors="replace")
    return data


def download_files(ctx, task_id, items, on_file=None, concurrency=DOWNLOAD_CONCURRENCY,
                   reader=None):
    """Download *items*; each payload is handed to *on_file* on the control
    thread, which normally hops to the main thread to apply it."""
    items = [item for item in items if item and item.path and item.kind != "dir"]
    report = TransferReport()
    if not items:
        return report

    read = reader or (lambda item: _default_reader(task_id, item))
    total = len(items)
    total_bytes = sum(item_size(item) for item in items)
    sent = 0
    pending = {}
    iterator = iter(items)

    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="cfd-download") as pool:
        while True:
            while len(pending) < concurrency:
                item = next(iterator, None)
                if item is None:
                    break
                ctx.check_cancel()
                pending[pool.submit(with_retries, lambda item=item: read(item))] = item
            if not pending:
                break
            finished, _ = wait(pending, timeout=POOL_WAIT, return_when=FIRST_COMPLETED)
            for future in finished:
                item = pending.pop(future)
                try:
                    payload = future.result()
                except Exception as error:
                    report.failed += 1
                    report.failures.append((item.path, str(error)))
                    ctx.log("download failed: %s: %s" % (item.path, error), level="error")
                    continue
                report.done += 1
                sent += item_size(item)
                if on_file is not None:
                    ctx.check_cancel()
                    on_file(item.path, payload)
            ctx.progress(report.done + report.failed, total, sent, total_bytes)
            yield ctx.wait(0.02)

    report.bytes = sent
    return report


# -- listing --------------------------------------------------------------

def _walk(ctx, task_id, root, seen, listed_dirs):
    """List one directory tree the slow way; generator returning items."""
    found = []
    entries = view.list_task_files(task_id, root)
    listed_dirs.add(root)
    for entry in entries:
        name = str(entry.get("file") or "")
        if not name:
            continue
        child = "%s/%s" % (root, name) if root else name
        if entry.get("kind") == "dir":
            if child in listed_dirs:
                continue
            found.extend((yield from _walk(ctx, task_id, child, seen, listed_dirs)))
        else:
            if child not in seen:
                seen.add(child)
                found.append(TransferItem(path=child, size=int(entry.get("size") or 0)))
            ctx.progress(len(found), None)
            yield ctx.wait(0)
    return found


def list_tree(ctx, task_id, root=""):
    """Every file under *root*: one bulk request when the gateway supports it."""
    items = []
    seen = set()
    if capabilities.has("file_tree"):
        body = view.recursive_task_tree(task_id, root)
        entries = body.get("entries") if isinstance(body, dict) else body
        truncated = bool(body.get("truncated")) if isinstance(body, dict) else False
        items = [item for item in _to_items(entries) if item.path not in seen]
        seen.update(item.path for item in items)
        if not truncated:
            ctx.log("Listed %d task files" % len(items), level="debug")
            return items
        ctx.log("File tree was truncated; listing directory by directory", level="info")
        directories = sorted({item.path for item in items if item.kind == "dir"})
        if not directories:
            directories = sorted({
                str(entry.get("path") or "")
                for entry in entries or []
                if isinstance(entry, dict) and entry.get("kind") == "dir"
            } - {""})
        listed = {"", root.strip("/")}
        for directory in directories:
            if directory in listed:
                continue
            more = yield from _walk(ctx, task_id, directory, seen, listed)
            items.extend(more)
            yield ctx.wait(0.02)
        return items

    listed = set()
    more = yield from _walk(ctx, task_id, root.strip("/"), seen, listed)
    return items + more


# -- delete ---------------------------------------------------------------

def _delete_one(task_id, path):
    try:
        view.delete_task_file(task_id, path)
    except RequestError as exc:
        if exc.status_code != 404:   # already gone is success
            raise


def _delete_report(response, chunk):
    done = 0
    failed = []
    freed = 0
    if isinstance(response, dict):
        deleted = response.get("deleted") or []
        failed = list(response.get("failed") or [])
        freed = int(response.get("freed_bytes") or 0)
        if deleted:
            done = len(deleted)
        elif failed:
            done = max(0, len(chunk) - len(failed))
        else:
            done = len(chunk)
    else:
        done = len(chunk)
    return done, failed, freed


def delete_paths(ctx, task_id, paths, recursive=True, concurrency=DEFAULT_CONCURRENCY):
    """Delete paths, one bulk request when the gateway advertises it."""
    paths = sorted({str(path).strip("/") for path in paths if str(path or "").strip("/")})
    report = DeleteReport()
    if not paths:
        return report
    total = len(paths)

    if capabilities.has("file_bulk_delete"):
        for chunk in _chunks(paths, CHUNK_PATHS):
            ctx.check_cancel()
            response = with_retries(lambda chunk=chunk: view.bulk_delete_task_files(
                task_id, chunk, recursive=recursive, ignore_missing=True
            ))
            done, failures, freed = _delete_report(response, chunk)
            report.done += done
            report.freed_bytes += freed
            for failure in failures:
                name = _name(failure)
                report.failures.append((name, str(failure)))
            report.failed = len(report.failures)
            ctx.progress(report.done, total, report.freed_bytes, None)
            yield ctx.wait(0.02)
        return report

    # Deepest paths first so a directory is empty before it is removed.
    ordered = sorted(paths, key=lambda path: (path.count("/"), len(path)), reverse=True)
    pending = {}
    iterator = iter(ordered)
    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="cfd-delete") as pool:
        while True:
            while len(pending) < concurrency:
                path = next(iterator, None)
                if path is None:
                    break
                ctx.check_cancel()
                pending[pool.submit(with_retries, lambda path=path: _delete_one(task_id, path))] = path
            if not pending:
                break
            finished, _ = wait(pending, timeout=POOL_WAIT, return_when=FIRST_COMPLETED)
            for future in finished:
                path = pending.pop(future)
                try:
                    future.result()
                    report.done += 1
                except JobCancelled:
                    raise
                except Exception as error:
                    report.failures.append((path, str(error)))
                    report.failed = len(report.failures)
                    ctx.log("delete failed: %s: %s" % (path, error), level="error")
            ctx.progress(report.done, total)
            yield ctx.wait(0.02)
    return report


# -- staged uploads and archives ------------------------------------------

def upload_url(ctx, task_id, path, size, sha256=""):
    return with_retries(lambda: view.create_upload_url(task_id, path, size, sha256=sha256))


def import_staged(ctx, task_id, key, path, **options):
    return with_retries(lambda: view.import_staged_file(task_id, key, path, **options))


def _await_pool_task(ctx, fn, phase, *args, **kwargs):
    """Run one blocking function on a worker and yield until it finishes."""
    ctx.phase(phase)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="cfd-job") as pool:
        future = pool.submit(fn, *args, **kwargs)
        while not future.done():
            ctx.check_cancel()
            yield ctx.wait(POOL_WAIT)
        return future.result()


def build_zip(items, on_item=None):
    """Zip items with task-relative entry names. Runs on a worker thread."""
    spool = tempfile.SpooledTemporaryFile(max_size=64 * 1024 * 1024)
    total = len(items)
    with zipfile.ZipFile(spool, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
        for index, item in enumerate(items):
            if on_item is not None:
                on_item(index, total)
            archive.writestr(item.path.strip("/"), _read_bytes(item))
    size = spool.tell()
    spool.seek(0)
    return spool, size


def upload_archive(ctx, task_id, path, items):
    """Zip *items*, upload the archive to a staged key and import it."""
    items = [item for item in items if item and item.path]
    report = ImportReport()
    if not items:
        return report

    def progress_item(index, total):
        ctx.progress(index, total)

    archive, size = yield from _await_pool_task(
        ctx, build_zip, "compressing %d files" % len(items), items, on_item=progress_item
    )
    try:
        result = yield from _await_pool_task(
            ctx, upload_url, "requesting an upload", ctx, task_id, path, size
        )
        url = str((result or {}).get("url") or (result or {}).get("upload_url") or "")
        key = str((result or {}).get("key") or "")
        if not url:
            raise TransferError("The gateway did not return an upload URL")

        yield from _await_pool_task(
            ctx, lambda: with_retries(lambda: view.put_presigned(url, archive, size=size)),
            "uploading %s" % human_bytes(size),
        )

        response = yield from _await_pool_task(
            ctx, import_staged, "extracting the archive",
            ctx, task_id, key, path, archive="zip", overwrite=True,
        )
        report.imported = int((response or {}).get("imported") or len(items))
        report.files = int((response or {}).get("files") or len(items))
        report.bytes = size
        report.response = response if isinstance(response, dict) else {}
        return report
    finally:
        try:
            archive.close()
        except Exception:
            pass
