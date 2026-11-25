"""Local target is sent by the same submit path the CFD demo uses."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from procedural_compute.core.utils.compute import view


class _Settings:
    def __init__(self, run_local: bool) -> None:
        self.run_local = run_local
        self.instance_type = "c7i.2xlarge"
        self.num_nodes = 1
        self.max_runtime_minutes = 30
        self.task_name = ""
        self.task_id = ""
        self.task_data = ""


class LocalTargetTests(unittest.TestCase):
    def test_run_params_local(self) -> None:
        params = view.run_params(_Settings(True))
        self.assertEqual(params["target"], "local")
        self.assertEqual(params["num_nodes"], 1)

    def test_launch_task_marks_files_ready(self) -> None:
        user = MagicMock()
        user.request.side_effect = [
            {"task_id": "tid-1", "status": "QUEUED"},
            {"task_id": "tid-1", "status": "QUEUED", "name": "demo"},
            None,
            {"task_id": "tid-1", "status": "CLAIMABLE"},
        ]
        settings = _Settings(True)
        with (
            patch.object(view, "ensure_project", return_value={"project_id": "proj-1"}),
            patch.object(view, "_user", return_value=user),
            patch.object(view, "store_task"),
        ):
            view.launch_task(settings, "demo", {"cmd": "wind_tunnel"})
        posted = user.request.call_args_list[0]
        self.assertEqual(posted.args[0], "POST")
        self.assertEqual(posted.args[2]["target"], "local")
        uploaded = user.request.call_args_list[2].args[2]
        body = json.loads(uploaded.decode("utf-8"))
        self.assertEqual(body["cmd"], "wind_tunnel")
        ready = user.request.call_args_list[3]
        self.assertIn("/files-ready", ready.args[1])


if __name__ == "__main__":
    unittest.main(argv=["test_run_local"])
