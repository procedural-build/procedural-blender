"""A run job against a fake gateway: order, busy task, no blind submit retry."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from procedural_compute.cfd import jobs as cfd_jobs
from procedural_compute.core.jobs import capabilities, main_queue, transfer
from procedural_compute.core.jobs.job import Job, JobContext, TaskBusy
from procedural_compute.core.jobs.runner import Runner
from procedural_compute.core.jobs.settings import RunSettings
from procedural_compute.core.utils import secrets
from procedural_compute.core.utils.compute import view
from procedural_compute.core.utils.compute.auth import USER, User
from procedural_compute.core.utils.compute.exceptions import RequestError


def _route(user):
    return [(call.args[0], call.args[1]) for call in user.request.call_args_list]


class _Harness:
    def __init__(self, settings, plan):
        self.clock = [0.0]
        self.runner = Runner(clock=lambda: self.clock[0])
        self.job = Job(kind=plan.kind, label="test", plan=plan,
                       scene_epoch=main_queue.current_scene_epoch())
        self.job.iter = cfd_jobs.cfd_run_script(JobContext(self.job), plan)
        self.runner.submit(self.job)

    def run(self, limit=400):
        for _ in range(limit):
            if self.job.is_terminal and not main_queue.pending():
                return self.job
            self.runner.tick(now=self.clock[0])
            self.clock[0] += 1.0
            main_queue.drain()
        raise AssertionError("job did not finish: %s" % self.job.snapshot())


class RunScriptTests(unittest.TestCase):
    def setUp(self):
        main_queue.drain()
        capabilities.reset()
        self.settings = RunSettings(
            project_name="Demos", project_id="proj-1", task_name="demo", run_local=True
        )

    def _plan(self, uploads=()):
        return cfd_jobs.RunPlan(
            settings=self.settings,
            name="demo",
            config={"cmd": "pipeline"},
            uploads=list(uploads),
        )

    def test_gateway_order_is_submit_config_uploads_ready_then_poll(self):
        user = MagicMock()
        user.request.side_effect = [
            {"task_id": "tid-1"},
            {"task_id": "tid-1", "name": "demo", "status": "QUEUED"},
            {"config": {}},
        ]
        order = []
        uploads = [transfer.TransferItem(path="a.stl", size=1, payload=b"x")]

        def upload_file(task_id, path, payload, size=None, **options):
            order.append(("upload", path))
            return {"ok": True}

        with (
            patch.object(view, "_user", return_value=user),
            patch.object(view, "ensure_project", return_value={"project_id": "proj-1"}),
            patch.object(view, "find_named_task", side_effect=view.DoesNotExist("none")),
            patch.object(view, "store_task"),
            patch.object(view, "store_project"),
            patch.object(cfd_jobs, "apply_to_scene"),
            patch.object(view, "upload_file", upload_file),
            patch.object(view, "files_ready",
                         side_effect=lambda task_id: order.append(("ready", task_id))),
            patch.object(view, "poll_task",
                         side_effect=lambda task_id: {"task_id": task_id, "status": "COMPLETED"}),
        ):
            job = _Harness(self.settings, self._plan(uploads)).run()

        self.assertEqual(job.state.value, "DONE")
        routes = _route(user)
        self.assertTrue(routes[0][1].endswith("/v1/project/proj-1/task"))
        self.assertTrue(routes[1][1].endswith("/v1/task/tid-1"))
        self.assertTrue(routes[2][1].endswith("/v1/task/tid-1/config"))
        self.assertEqual(order, [("upload", "a.stl"), ("ready", "tid-1")])

    def test_a_busy_task_parks_the_job_then_resubmits(self):
        settings = RunSettings(
            project_name="Demos", project_id="proj-1", task_name="demo",
            task_id="tid-1", run_local=True,
        )
        attempts = {"count": 0}

        def launch_task(settings, name, config, **options):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise TaskBusy({"task_id": "tid-1", "status": "RUNNING"})
            return {"task_id": "tid-1", "status": "QUEUED"}

        with (
            patch.object(view, "launch_task", launch_task),
            patch.object(view, "poll_task",
                         side_effect=lambda task_id: {"task_id": task_id, "status": "COMPLETED"}),
            patch.object(view, "store_task"),
            patch.object(view, "store_project"),
            patch.object(cfd_jobs, "apply_to_scene"),
            patch.object(view, "files_ready"),
        ):
            job = _Harness(settings, self._plan()).run()

        self.assertEqual(job.state.value, "DONE")
        self.assertEqual(attempts["count"], 2)

    def test_a_submit_error_is_not_retried(self):
        settings = RunSettings(
            project_name="Demos", project_id="proj-1", task_name="demo", run_local=True
        )
        attempts = {"count": 0}

        def launch_task(settings, name, config, **options):
            attempts["count"] += 1
            raise RequestError("gateway timeout", 504)

        with (
            patch.object(view, "launch_task", launch_task),
            patch.object(view, "store_task"),
            patch.object(view, "store_project"),
            patch.object(cfd_jobs, "apply_to_scene"),
        ):
            job = _Harness(settings, self._plan()).run()

        self.assertEqual(job.state.value, "FAILED")
        self.assertEqual(attempts["count"], 1)
        self.assertIn("gateway timeout", job.error)


class SessionMergeTests(unittest.TestCase):
    def test_a_job_clone_refreshes_without_touching_the_live_user(self):
        live = User("demo", "pw", host="http://gw", accounts_host="http://acct")
        live._access_token = "old"
        clone = live.clone()
        clone._access_token = "new"
        self.assertEqual(live.token, "old")
        self.assertTrue(secrets.merge_session(clone, target=live))
        self.assertEqual(live.token, "new")

    def test_tokens_from_a_different_account_are_dropped(self):
        live = User("demo", "pw", host="http://gw", accounts_host="http://acct")
        clone = live.clone()
        clone.username = "someone-else"
        clone._access_token = "new"
        self.assertFalse(secrets.merge_session(clone, target=live))


if __name__ == "__main__":
    unittest.main(argv=["test_jobs_gateway"])
