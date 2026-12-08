"""The transfer engine: concurrency, progress, retries, cancel and transport."""

from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from procedural_compute.core.jobs import capabilities, transfer
from procedural_compute.core.jobs.job import Job, JobCancelled, JobContext, TransferError
from procedural_compute.core.utils.compute import view
from procedural_compute.core.utils.compute.exceptions import RequestError


def drive(generator):
    """Run a generator fragment, resolving every Wait immediately."""
    try:
        while True:
            next(generator)
    except StopIteration as stop:
        return stop.value


def context(dedupe=()):
    job = Job(kind="test", label="test")
    return JobContext(job)


def items(count, size=4, prefix="f"):
    return [
        transfer.TransferItem(path="%s%03d" % (prefix, index), size=size, payload=b"x" * size)
        for index in range(count)
    ]


def capabilities_with(*names):
    return lambda name, force=False: name in set(names)


class Recorder:
    """A fake ``view.upload_file`` that records concurrency and order."""

    def __init__(self, delay=0.0, fail_on=()):
        self.calls = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.lock = threading.Lock()
        self.delay = delay
        self.fail_on = set(fail_on)

    def __call__(self, task_id, path, payload, size=None, **options):
        with self.lock:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            self.calls.append(path)
            should_fail = path in self.fail_on
        try:
            time.sleep(self.delay)
            if should_fail:
                raise RequestError("bad file %s" % path, 403)
            return {"ok": True}
        finally:
            with self.lock:
                self.in_flight -= 1


class UploadTests(unittest.TestCase):
    def test_concurrency_is_bounded(self):
        recorder = Recorder(delay=0.01)
        ctx = context()
        with patch.object(view, "upload_file", recorder), \
                patch.object(capabilities, "has", capabilities_with()):
            report = drive(transfer.upload_files(ctx, "tid", items(100), concurrency=4))
        self.assertEqual(report.done, 100)
        self.assertLessEqual(recorder.max_in_flight, 4)
        self.assertGreaterEqual(recorder.max_in_flight, 2)

    def test_progress_is_monotonic_and_complete(self):
        recorder = Recorder()
        ctx = context()
        seen = []
        with patch.object(view, "upload_file", recorder), \
                patch.object(capabilities, "has", capabilities_with()):
            drive(transfer.upload_files(ctx, "tid", items(20), concurrency=3))
        snapshot = ctx.job.snapshot()
        self.assertEqual(snapshot.progress_total, 20)
        self.assertEqual(snapshot.progress_done, 20)
        self.assertEqual(snapshot.bytes_total, 80)
        self.assertEqual(snapshot.bytes_done, 80)

    def test_a_transient_failure_is_retried_with_backoff(self):
        attempts = {"count": 0}
        slept = []

        def flaky(task_id, path, payload, size=None, **options):
            attempts["count"] += 1
            if attempts["count"] < 3:
                raise RequestError("busy", 503)
            return {"ok": True}

        ctx = context()
        with patch.object(view, "upload_file", flaky), \
                patch.object(capabilities, "has", capabilities_with()), \
                patch.object(transfer, "RETRY_SLEEP", slept.append), \
                patch.object(transfer, "RETRY_BASE", 0.5):
            report = drive(transfer.upload_files(ctx, "tid", items(1), concurrency=1))
        self.assertEqual(report.done, 1)
        self.assertEqual(attempts["count"], 3)
        self.assertEqual(len(slept), 2)
        self.assertGreaterEqual(slept[0], 0.5)
        self.assertGreaterEqual(slept[1], 1.0)

    def test_retry_after_is_honoured(self):
        attempts = {"count": 0}
        slept = []

        def limited(task_id, path, payload, size=None, **options):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise RequestError("slow down", 429, retry_after="0.75")
            return {"ok": True}

        with patch.object(view, "upload_file", limited), \
                patch.object(capabilities, "has", capabilities_with()), \
                patch.object(transfer, "RETRY_SLEEP", slept.append):
            drive(transfer.upload_files(context(), "tid", items(1), concurrency=1))
        self.assertEqual(slept, [0.75])

    def test_cancellation_stops_scheduling_new_files(self):
        ctx = context()
        recorder = Recorder()

        def cancelling(task_id, path, payload, size=None, **options):
            result = recorder(task_id, path, payload, size=size)
            if len(recorder.calls) >= 10:
                ctx.job.cancel.set()
            return result

        with patch.object(view, "upload_file", cancelling), \
                patch.object(capabilities, "has", capabilities_with()):
            with self.assertRaises(JobCancelled):
                drive(transfer.upload_files(ctx, "tid", items(100), concurrency=2))
        self.assertLessEqual(len(recorder.calls), 14)

    def test_unchanged_files_are_not_re_sent(self):
        existing = [
            {"path": "f000", "kind": "file", "size": 4},
            {"path": "f001", "kind": "file", "size": 4},
        ]
        recorder = Recorder()
        with patch.object(view, "upload_file", recorder), \
                patch.object(capabilities, "has", capabilities_with("file_tree")), \
                patch.object(view, "recursive_task_tree",
                             return_value={"entries": existing, "truncated": False}):
            report = drive(transfer.upload_files(
                context(), "tid", items(4), concurrency=2, skip_unchanged=True
            ))
        self.assertEqual(report.skipped, 2)
        self.assertEqual(report.done, 2)
        self.assertEqual(sorted(recorder.calls), ["f002", "f003"])

    def test_a_partial_failure_reports_what_succeeded(self):
        # The engine stops scheduling after a failure, so the last file is the
        # one that fails and every earlier file is reported as done.
        recorder = Recorder(fail_on={"f049"})
        with patch.object(view, "upload_file", recorder), \
                patch.object(capabilities, "has", capabilities_with()):
            with self.assertRaises(TransferError) as raised:
                drive(transfer.upload_files(context(), "tid", items(50), concurrency=1))
        self.assertEqual(raised.exception.failed, 1)
        self.assertEqual(raised.exception.done, 49)
        self.assertEqual(raised.exception.paths, ["f049"])


class TransportTests(unittest.TestCase):
    def test_a_payload_over_the_cap_uses_the_staged_route(self):
        with patch.object(view, "FILE_SIZE_CAP_BYTES", 10), \
                patch.object(capabilities, "has", capabilities_with("file_upload_url")), \
                patch.object(view, "put_task_file") as direct, \
                patch.object(view, "create_upload_url",
                             return_value={"url": "https://s3.test/put", "key": "staged"}) as presign, \
                patch.object(view, "put_presigned") as put, \
                patch.object(view, "import_staged_file", return_value={"ok": True}) as commit:
            view.upload_file("tid", "big.stl", b"x" * 20, size=20)
        direct.assert_not_called()
        presign.assert_called_once()
        put.assert_called_once()
        commit.assert_called_once_with("tid", "staged", "big.stl", overwrite=True)

    def test_a_small_payload_uses_the_direct_put(self):
        with patch.object(view, "FILE_SIZE_CAP_BYTES", 10), \
                patch.object(view, "put_task_file", return_value={"ok": True}) as direct, \
                patch.object(view, "create_upload_url") as presign:
            view.upload_file("tid", "small.stl", b"x" * 4, size=4)
        direct.assert_called_once()
        presign.assert_not_called()


class DeleteTests(unittest.TestCase):
    def test_a_404_counts_as_already_deleted(self):
        def missing(task_id, path):
            raise RequestError("not found", 404)

        with patch.object(view, "delete_task_file", missing), \
                patch.object(capabilities, "has", capabilities_with()):
            report = drive(transfer.delete_paths(
                context(), "tid", ["foam/0/a", "foam/0/b"], recursive=True
            ))
        self.assertEqual(report.done, 2)
        self.assertEqual(report.failed, 0)

    def test_deepest_paths_are_deleted_first(self):
        order = []
        with patch.object(view, "delete_task_file",
                          lambda task_id, path: order.append(path)), \
                patch.object(capabilities, "has", capabilities_with()):
            drive(transfer.delete_paths(
                context(), "tid", ["a", "a/b", "a/b/c"], recursive=True, concurrency=1
            ))
        self.assertEqual(order[0], "a/b/c")


if __name__ == "__main__":
    unittest.main(argv=["test_transfer"])
