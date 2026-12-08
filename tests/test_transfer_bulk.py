"""Bulk transfer paths: capability gating, chunking, truncation and archives."""

from __future__ import annotations

import io
import sys
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from procedural_compute.core.jobs import capabilities, transfer
from procedural_compute.core.jobs.job import Job, JobCancelled, JobContext
from procedural_compute.core.utils.compute import view
from procedural_compute.core.utils.compute.exceptions import RequestError

from test_transfer import capabilities_with, context, drive, items


class BulkDeleteTests(unittest.TestCase):
    def test_without_the_capability_each_file_is_deleted(self):
        calls = []
        with patch.object(view, "delete_task_file",
                          lambda task_id, path: calls.append(path)), \
                patch.object(capabilities, "has", capabilities_with()), \
                patch.object(view, "bulk_delete_task_files") as bulk:
            report = drive(transfer.delete_paths(context(), "tid", ["a/b", "a/c"]))
        bulk.assert_not_called()
        self.assertEqual(report.done, 2)
        self.assertEqual(sorted(calls), ["a/b", "a/c"])

    def test_the_capability_sends_one_request(self):
        with patch.object(capabilities, "has", capabilities_with("file_bulk_delete")), \
                patch.object(view, "bulk_delete_task_files",
                             return_value={"deleted": ["a", "b"], "freed_bytes": 10}) as bulk:
            report = drive(transfer.delete_paths(context(), "tid", ["a", "b"]))
        bulk.assert_called_once()
        self.assertEqual(report.done, 2)
        self.assertEqual(report.freed_bytes, 10)

    def test_large_path_lists_are_chunked(self):
        paths = ["file-%04d" % index for index in range(2500)]
        chunks = []

        def bulk_delete(task_id, chunk, recursive=True, ignore_missing=True):
            chunks.append(list(chunk))
            return {"deleted": list(chunk)}

        with patch.object(capabilities, "has", capabilities_with("file_bulk_delete")), \
                patch.object(view, "bulk_delete_task_files", bulk_delete):
            report = drive(transfer.delete_paths(context(), "tid", paths))
        self.assertEqual(len(chunks), 3)
        self.assertEqual(sum(len(chunk) for chunk in chunks), 2500)
        self.assertEqual(report.done, 2500)

    def test_a_cancel_between_chunks_stops_further_calls(self):
        paths = ["file-%04d" % index for index in range(2500)]
        ctx = context()
        calls = []

        def bulk_delete(task_id, chunk, recursive=True, ignore_missing=True):
            calls.append(list(chunk))
            ctx.job.cancel.set()
            return {"deleted": list(chunk)}

        with patch.object(capabilities, "has", capabilities_with("file_bulk_delete")), \
                patch.object(view, "bulk_delete_task_files", bulk_delete):
            with self.assertRaises(JobCancelled):
                drive(transfer.delete_paths(ctx, "tid", paths))
        self.assertEqual(len(calls), 1)


class ListingTests(unittest.TestCase):
    def test_a_truncated_tree_falls_back_to_directories(self):
        entries = [
            {"path": "foam", "kind": "dir"},
            {"path": "foam/a.stl", "kind": "file", "size": 1},
        ]
        directories = {
            "foam": [
                {"file": "a.stl", "kind": "file", "size": 1},
                {"file": "sub", "kind": "dir"},
            ],
            "foam/sub": [{"file": "b.stl", "kind": "file", "size": 2}],
        }

        def list_files(task_id, path=""):
            return directories.get(path, [])

        with patch.object(capabilities, "has", capabilities_with("file_tree")), \
                patch.object(view, "recursive_task_tree",
                             return_value={"entries": entries, "truncated": True}), \
                patch.object(view, "list_task_files", list_files):
            found = drive(transfer.list_tree(context(), "tid"))
        paths = {item.path for item in found if item.kind != "dir"}
        self.assertEqual(paths, {"foam/a.stl", "foam/sub/b.stl"})


class ArchiveTests(unittest.TestCase):
    def test_zip_entry_names_are_the_task_paths(self):
        payload, _size = transfer.build_zip(items(3))
        try:
            with zipfile.ZipFile(payload) as archive:
                names = sorted(archive.namelist())
        finally:
            payload.close()
        self.assertEqual(names, ["f000", "f001", "f002"])

    def test_the_archive_route_is_used_when_advertised(self):
        recorder = []

        class _Report:
            files = 4
            bytes = 10

        def archive(ctx, task_id, path, items_in):
            recorder.append((task_id, path, [item.path for item in items_in]))
            yield ctx.wait(0)
            return _Report()

        with patch.object(capabilities, "has",
                          capabilities_with("archive_upload", "file_upload_url")), \
                patch.object(transfer, "upload_archive", archive):
            report = drive(transfer.upload_items(context(), "tid", items(4)))
        self.assertEqual(len(recorder), 1)
        self.assertEqual(report.done, 4)

    def test_without_the_capability_the_files_go_one_by_one(self):
        calls = []
        with patch.object(capabilities, "has", capabilities_with()), \
                patch.object(view, "upload_file",
                             lambda task_id, path, payload, size=None, **kw: calls.append(path)):
            report = drive(transfer.upload_items(context(), "tid", items(3)))
        self.assertEqual(sorted(calls), ["f000", "f001", "f002"])
        self.assertEqual(report.done, 3)

    def test_an_archive_upload_presigns_puts_and_imports(self):
        ctx = context()
        with patch.object(view, "create_upload_url",
                          return_value={"url": "https://s3.test/x", "key": "k1"}), \
                patch.object(view, "put_presigned") as put, \
                patch.object(view, "import_staged_file",
                             return_value={"imported": 2, "files": 2}) as commit:
            report = drive(transfer.upload_archive(ctx, "tid", "uploads/case.zip", items(2)))
        put.assert_called_once()
        self.assertEqual(commit.call_args.kwargs.get("archive"), "zip")
        self.assertEqual(report.files, 2)

    def test_a_failed_import_leaves_the_job_failed(self):
        def broken(task_id, key, path, **options):
            raise RequestError("import failed", 500)

        with patch.object(view, "create_upload_url",
                          return_value={"url": "https://s3.test/x", "key": "k1"}), \
                patch.object(view, "put_presigned"), \
                patch.object(transfer, "RETRY_SLEEP", lambda _s: None), \
                patch.object(transfer, "RETRY_BASE", 0.0), \
                patch.object(view, "import_staged_file", broken):
            with self.assertRaises(RequestError):
                drive(transfer.upload_archive(context(), "tid", "uploads/case.zip", items(2)))


if __name__ == "__main__":
    unittest.main(argv=["test_transfer_bulk"])
