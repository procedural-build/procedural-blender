"""Local target runs one task per case: submit once, then re-queue it."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from procedural_compute.core.utils.compute import view


class _Settings:
    def __init__(self, run_local: bool, task_id: str = "", task_name: str = "demo") -> None:
        self.run_local = run_local
        self.instance_type = "c7i.2xlarge"
        self.num_nodes = 1
        self.max_runtime_minutes = 30
        self.task_name = task_name
        self.task_id = task_id
        self.task_data = ""
        self.project_name = "Demos"
        self.project_number = ""
        self.project_id = "proj-1"
        self.project_data = ""


def _route(user: MagicMock) -> list:
    """Return ``(method, url, data)`` for each recorded gateway call."""
    return [
        (call.args[0], call.args[1], call.args[2] if len(call.args) > 2 else None)
        for call in user.request.call_args_list
    ]


class LocalTargetTests(unittest.TestCase):
    def test_run_params_local(self) -> None:
        params = view.run_params(_Settings(True))
        self.assertEqual(params["target"], "local")
        self.assertEqual(params["num_nodes"], 1)

    def test_launch_task_submits_stores_config_then_marks_ready(self) -> None:
        user = MagicMock()
        user.request.side_effect = [
            {"task_id": "tid-1", "status": "QUEUED"},
            {"task_id": "tid-1", "status": "QUEUED", "name": "demo"},
            {"config": {}},
            {"task_id": "tid-1", "status": "CLAIMABLE"},
        ]
        settings = _Settings(True)
        with (
            patch.object(view, "ensure_project", return_value={"project_id": "proj-1"}),
            patch.object(view, "_user", return_value=user),
            patch.object(view, "find_named_task", side_effect=view.DoesNotExist("none")),
            patch.object(view, "store_task"),
        ):
            view.launch_task(settings, "demo", {"cmd": "wind_tunnel"})
        calls = _route(user)
        self.assertEqual(calls[0][0], "POST")
        self.assertEqual(calls[0][2]["target"], "local")
        self.assertTrue(calls[2][1].endswith("/v1/task/tid-1/config"))
        self.assertEqual(calls[2][2]["config"]["cmd"], "wind_tunnel")
        self.assertIn("/files-ready", calls[3][1])

    def test_second_step_queues_the_same_task_again(self) -> None:
        """The case directory is shared: no new task id, one requeue call."""
        user = MagicMock()
        user.request.side_effect = [
            {"task_id": "tid-1", "status": "COMPLETED", "target": "local"},
            {"task_id": "tid-1", "status": "QUEUED", "target": "local"},
            {"task_id": "tid-1", "status": "CLAIMABLE", "target": "local"},
        ]
        settings = _Settings(True, task_id="tid-1")
        with (
            patch.object(view, "ensure_project", return_value={"project_id": "proj-1"}),
            patch.object(view, "_user", return_value=user),
            patch.object(view, "store_task"),
        ):
            task = view.launch_task(settings, "demo", {"cmd": "write_solution"})
        calls = _route(user)
        self.assertEqual(calls[0][0], "GET")
        self.assertTrue(calls[1][1].endswith("/v1/task/tid-1/requeue"))
        self.assertEqual(calls[1][2]["config"]["cmd"], "write_solution")
        self.assertIn("/files-ready", calls[2][1])
        self.assertEqual(task["task_id"], "tid-1")

    def test_upload_happens_before_files_ready(self) -> None:
        """The runner can only download what exists when the task is marked ready."""
        user = MagicMock()
        user.request.side_effect = [
            {"task_id": "tid-1", "status": "COMPLETED", "target": "local"},
            {"task_id": "tid-1", "status": "QUEUED", "target": "local"},
            {"task_id": "tid-1", "status": "CLAIMABLE", "target": "local"},
        ]
        settings = _Settings(True, task_id="tid-1")
        order: list[str] = []
        with (
            patch.object(view, "ensure_project", return_value={"project_id": "proj-1"}),
            patch.object(view, "_user", return_value=user),
            patch.object(view, "store_task"),
        ):
            view.launch_task(
                settings,
                "demo",
                {"cmd": "pipeline"},
                upload=lambda task: order.append("upload"),
            )
        self.assertEqual(order, ["upload"])
        self.assertTrue(_route(user)[-1][1].endswith("/files-ready"))

    def test_a_task_still_running_is_waited_for(self) -> None:
        """A second button press waits for the first run instead of overwriting it."""
        user = MagicMock()
        user.request.side_effect = [
            {"task_id": "tid-1", "status": "RUNNING", "target": "local"},
            {"task_id": "tid-1", "status": "COMPLETED", "target": "local"},
            {"task_id": "tid-1", "status": "QUEUED", "target": "local"},
            {"task_id": "tid-1", "status": "CLAIMABLE", "target": "local"},
        ]
        settings = _Settings(True, task_id="tid-1")
        with (
            patch.object(view, "ensure_project", return_value={"project_id": "proj-1"}),
            patch.object(view, "_user", return_value=user),
            patch.object(view, "store_task"),
            patch.object(view.time, "sleep"),
        ):
            view.launch_task(settings, "demo", {"cmd": "pipeline"})
        calls = _route(user)
        self.assertTrue(calls[2][1].endswith("/v1/task/tid-1/requeue"))

    def test_wait_false_reports_a_busy_task_instead_of_blocking(self) -> None:
        """A job parks on TaskBusy; the control thread never sleeps."""
        user = MagicMock()
        user.request.side_effect = [
            {"task_id": "tid-1", "status": "RUNNING", "target": "local"},
        ]
        settings = _Settings(True, task_id="tid-1")
        with (
            patch.object(view, "ensure_project", return_value={"project_id": "proj-1"}),
            patch.object(view, "_user", return_value=user),
            patch.object(view, "store_task"),
            patch.object(view.time, "sleep") as sleep,
        ):
            with self.assertRaises(view.TaskBusy) as raised:
                view.launch_task(settings, "demo", {"cmd": "pipeline"}, wait=False)
        self.assertEqual(raised.exception.task["task_id"], "tid-1")
        sleep.assert_not_called()

    def test_an_awaiting_task_is_reused_without_a_requeue(self) -> None:
        """A task created for geometry upload is queued, not submitted twice."""
        user = MagicMock()
        user.request.side_effect = [
            {
                "task_id": "tid-1",
                "status": "QUEUED",
                "target": "local",
                "local_phase": "awaiting_files",
            },
            {"config": {}},
            {"task_id": "tid-1", "status": "CLAIMABLE", "target": "local"},
        ]
        settings = _Settings(True, task_id="tid-1")
        with (
            patch.object(view, "ensure_project", return_value={"project_id": "proj-1"}),
            patch.object(view, "_user", return_value=user),
            patch.object(view, "store_task"),
        ):
            view.launch_task(settings, "demo", {"cmd": "write_mesh"})
        calls = _route(user)
        self.assertTrue(calls[1][1].endswith("/v1/task/tid-1/config"))
        self.assertIn("/files-ready", calls[2][1])


    def test_a_reloaded_file_reuses_the_local_task_by_name(self) -> None:
        """No stored id must not create a second task with the same name"""
        user = MagicMock()
        user.request.side_effect = [
            {"task_id": "tid-1", "name": "demo", "status": "COMPLETED", "target": "local"},
            {"task_id": "tid-1", "status": "QUEUED", "target": "local"},
            {"task_id": "tid-1", "status": "CLAIMABLE", "target": "local"},
        ]
        settings = _Settings(True, task_name="demo")
        with (
            patch.object(view, "ensure_project", return_value={"project_id": "proj-1"}),
            patch.object(view, "_user", return_value=user),
            patch.object(
                view,
                "find_named_task",
                return_value={"task_id": "tid-1", "name": "demo", "target": "local", "status": "COMPLETED"},
            ),
            patch.object(view, "store_task"),
        ):
            view.launch_task(settings, "probe", {"cmd": "pipeline"})

        calls = _route(user)
        self.assertFalse(any(url.endswith("/task") and method == "POST" for method, url, _d in calls))
        self.assertTrue(any(url.endswith("/v1/task/tid-1/requeue") for _m, url, _d in calls))

    def test_duplicate_task_names_are_reported_with_the_ids(self) -> None:
        tasks = [
            {"task_id": "tid-1", "name": "demo", "submitted_at": "2026-01-01"},
            {"task_id": "tid-2", "name": "demo", "submitted_at": "2026-01-02"},
        ]
        with (
            patch.object(view, "list_project_tasks", return_value=[{"task_id": "tid-1"}, {"task_id": "tid-2"}]),
            patch.object(view, "get_task", side_effect=tasks),
        ):
            with self.assertRaises(view.MultipleObjectsReturned) as error:
                view.find_named_task("proj-1", "demo")

        self.assertIn("tid-1", str(error.exception))
        self.assertIn("tid-2", str(error.exception))
        self.assertIn("Load IDs", str(error.exception))

    def test_load_by_ids_fills_the_panel_from_a_task_id(self) -> None:
        settings = _Settings(True, task_id="tid-9")
        task = {"task_id": "tid-9", "name": "VWT - Basic", "project_id": "proj-9", "target": "local"}
        project = {"project_id": "proj-9", "name": "Demos - Blender", "number": 67}
        with (
            patch.object(view, "get_task", return_value=task),
            patch.object(view, "list_projects", return_value=[project]),
        ):
            view.load_by_ids(settings)

        self.assertEqual(settings.task_name, "VWT - Basic")
        self.assertEqual(settings.task_id, "tid-9")
        self.assertEqual(settings.project_id, "proj-9")
        self.assertEqual(settings.project_name, "Demos - Blender")

    def test_wait_for_task_retries_a_gateway_error(self) -> None:
        """A 500 from the gateway while polling must not stop the wait."""
        from procedural_compute.core.utils.compute.exceptions import RequestError

        task = {"task_id": "tid-1", "status": "RUNNING"}
        replies: list = [
            RequestError("Internal server error", 500),
            {"task_id": "tid-1", "status": "COMPLETED"},
        ]

        def fake_get_task(_task_id):
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        with (
            patch.object(view, "get_task", fake_get_task),
            patch.object(view.time, "sleep", lambda _seconds: None),
        ):
            finished = view.wait_for_task(task, timeout=5, poll=0)

        self.assertEqual(finished["status"], "COMPLETED")


if __name__ == "__main__":
    unittest.main(argv=["test_run_local"])
