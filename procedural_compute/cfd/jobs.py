"""The CFD job scripts and plan records.

An operator only validates inputs and builds a plan on the main thread; the
gateway work runs in these scripts on the job control thread. Everything in
this module is importable without ``bpy``: the domain callables (STL export,
result handlers, listing filters) are supplied by the operator.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field

from procedural_compute.core import jobs
from procedural_compute.core.jobs import transfer
from procedural_compute.core.jobs.job import JobCancelled, JobError
from procedural_compute.core.jobs.settings import RunSettings, apply_to_scene
from procedural_compute.core.utils.compute import view
from procedural_compute.core.utils.compute.exceptions import DoesNotExist, TaskBusy

logger = logging.getLogger(__name__)

DEFAULT_MONITOR_TIMEOUT = 6 * 60 * 60


# -- plan records ----------------------------------------------------------

@dataclass
class RunPlan:
    settings: RunSettings
    name: str
    config: dict = field(default_factory=dict)
    uploads: list = field(default_factory=list)
    task_type: str = "cfd"
    follow: bool = True
    monitor_timeout: float = DEFAULT_MONITOR_TIMEOUT
    queue_timeout: float = DEFAULT_MONITOR_TIMEOUT
    base_task_id: str = ""
    base_project_id: str = ""
    kind: str = "cfd.run"
    skip_unchanged: bool = True
    mark_ready: bool = True


@dataclass
class ProbeRunPlan:
    settings: RunSettings
    name: str
    build_config: object = None    # worker callable(task_id) -> MagPy config
    uploads: list = field(default_factory=list)
    follow: bool = True
    auto_load: bool = False
    monitor_timeout: float = DEFAULT_MONITOR_TIMEOUT
    queue_timeout: float = DEFAULT_MONITOR_TIMEOUT
    base_task_id: str = ""
    base_project_id: str = ""
    kind: str = "cfd.run"
    skip_unchanged: bool = True


@dataclass
class UploadPlan:
    settings: RunSettings
    items: list = field(default_factory=list)
    skip_unchanged: bool = True
    case_name: str = "geometry"
    base_task_id: str = ""
    base_project_id: str = ""
    kind: str = "cfd.upload"


@dataclass
class CleanPlan:
    settings: RunSettings
    keep: object = None            # predicate: path -> True when it must go
    base_task_id: str = ""
    base_project_id: str = ""
    kind: str = "cfd.clean"


@dataclass
class LoadPlan:
    settings: RunSettings
    task_id: str
    list_files: object = None      # worker callable -> list[TransferItem]
    apply: object = None           # main-thread callable (name, payload)
    reader: object = None          # worker callable (item) -> text
    concurrency: int = 2
    key: str = ""                  # distinguishes probe/matrix/window loads
    kind: str = "cfd.load_results"


@dataclass
class MetaPlan:
    settings: RunSettings = None
    operation: str = "sync"
    user: object = None
    task_id: str = ""
    base_task_id: str = ""
    base_project_id: str = ""
    panel: str = "CFD"             # which task panel to apply the ids to
    kind: str = "cfd.meta"


@dataclass
class MonitorPlan:
    settings: RunSettings
    task_id: str
    monitor_timeout: float = DEFAULT_MONITOR_TIMEOUT
    base_task_id: str = ""
    base_project_id: str = ""
    kind: str = "cfd.monitor"


def check_terminal(task):
    """Turn a failed or cancelled run into a job failure the panel explains."""
    task = task or {}
    status = str(task.get("status") or "")
    task_id = task.get("task_id") or "?"
    if status == "FAILED":
        raise JobError(
            "Task %s failed. Open it in the browser to read the runner log." % task_id
        )
    if status == "CANCELLED":
        raise JobCancelled("Task %s was cancelled on the server" % task_id)
    return task


# -- main-thread apply helpers --------------------------------------------

def apply_task_to_panel(plan, task=None, project=None):
    """Write the job's ids into the live panel, respecting user edits."""
    from procedural_compute.core.utils.compute.view import store_project, store_task

    settings = plan.settings
    if project is not None:
        store_project(settings, project)
    if task is not None:
        store_task(settings, task, getattr(plan, "name", None) or settings.task_name)
    import bpy
    task_panel = jobs.settings.panel_of(bpy.context.scene, getattr(plan, "panel", "CFD"))
    # An empty base means "the panel had no id when the job started": a task
    # or project id typed while it ran must still win.
    panel = apply_to_scene(
        settings,
        panel=task_panel,
        base_task_id=getattr(plan, "base_task_id", ""),
        base_project_id=getattr(plan, "base_project_id", ""),
    )
    _record_marker(panel, getattr(plan, "kind", ""), settings.task_id)
    return panel


def clear_task_panel(plan):
    import bpy
    task_panel = jobs.settings.panel_of(bpy.context.scene, getattr(plan, "panel", "CFD"))
    panel = apply_to_scene(plan.settings, panel=task_panel, base_task_id=None)
    panel.task_id = ""
    panel.task_data = ""
    return panel


def _record_marker(panel, kind, task_id):
    try:
        panel.last_job_kind = kind or ""
        panel.last_job_task_id = task_id or ""
        panel.last_job_started = time.strftime("%Y-%m-%dT%H:%M:%S")
    except AttributeError:
        # An older .blend opened before the properties were added.
        pass


def clone_user(login=True):
    """The signed-in user, cloned for one job. Main thread only."""
    from procedural_compute.core.utils.secrets import sync_user
    return sync_user(login=login).clone()


def login_plan(auth, settings, panel="CFD"):
    """Build the job's user from the panel, or the environment variables."""
    from procedural_compute.core.utils.compute.auth import USER, User
    from procedural_compute.core.utils.secrets import get_creds_from_environ

    username, password = auth.username, auth.password
    if not all((username, password)):
        username, password = get_creds_from_environ()
        logger.info("Trying to get username/password from Environment Variables")
    if not all((username, password)):
        raise JobError(
            "No credentials in the Blender panel or environment variables: "
            "PROCEDURAL_USER, PROCEDURAL_PASS"
        )

    user = User(
        username, password,
        host=auth.host,
        accounts_host=auth.accounts_host,
        company_id=auth.company_id,
    )
    # Keep the live user's identity in step so the job's refreshed tokens
    # merge back instead of being dropped as a different account.
    for name, value in (
        ("username", username), ("password", password),
        ("host_url", auth.host.rstrip("/")),
        ("accounts_url", auth.accounts_host.rstrip("/")),
        ("company_id", auth.company_id),
    ):
        setattr(USER[0], name, value)
    return MetaPlan(settings=settings, operation="login", user=user, panel=panel)


def refresh_plan(auth, settings, panel="CFD"):
    user = clone_user()
    user.company_id = auth.company_id
    return MetaPlan(settings=settings, operation="refresh", user=user, panel=panel)


# -- scripts ---------------------------------------------------------------

def cfd_run_script(ctx, plan):
    settings = plan.settings
    while True:
        try:
            task = ctx.call(
                "starting task", view.launch_task,
                settings, plan.name, plan.config,
                task_type=plan.task_type,
                upload=None,
                wait=False,
                ready=False,
                on_project=lambda project: ctx.main("storing project", apply_task_to_panel, plan, None, project),
            )
            break
        except TaskBusy as busy:
            task_id = str(busy.task.get("task_id") or "")
            ctx.phase("waiting for the previous run of %s" % (task_id or plan.name))
            yield from ctx.await_terminal(task_id, plan.queue_timeout)

    ctx.job.set_task_id(task.get("task_id"))
    ctx.main("storing task", apply_task_to_panel, plan, task, None)

    if plan.uploads:
        report = yield from transfer.upload_items(
            ctx, task["task_id"], plan.uploads, skip_unchanged=plan.skip_unchanged
        )
        ctx.log("uploaded %d file(s), %s" % (report.done, transfer.human_bytes(report.bytes)))

    if plan.mark_ready and view.run_params(settings)["target"] == "local":
        ctx.call("marking files ready", view.files_ready, task["task_id"])

    if plan.follow:
        task = yield from ctx.await_terminal(task["task_id"], plan.monitor_timeout)
        ctx.main("storing task", apply_task_to_panel, plan, task, None)
        check_terminal(task)
    return task


def cfd_probe_script(ctx, plan):
    """Submit a probe run, building its config on the worker.

    The sampled times need a task listing, which is I/O; the operator supplies
    *build_config* so this script stays free of scene state.
    """
    task_id = (plan.settings.task_id or "").strip()
    if not task_id:
        raise JobError("No task selected. Use CFD > Task > Get or Create first.")
    config = ctx.call("building the probe config", plan.build_config, task_id)

    run = RunPlan(
        settings=plan.settings,
        name=plan.name,
        config=config,
        uploads=plan.uploads,
        follow=plan.follow,
        monitor_timeout=plan.monitor_timeout,
        queue_timeout=plan.queue_timeout,
        base_task_id=plan.base_task_id,
        base_project_id=plan.base_project_id,
        kind=plan.kind,
        skip_unchanged=plan.skip_unchanged,
    )
    return (yield from cfd_run_script(ctx, run))


def cfd_upload_script(ctx, plan):
    settings = plan.settings
    task = ctx.call("preparing the task", view.ensure_case_task, settings, plan.case_name)
    ctx.job.set_task_id(task.get("task_id"))
    ctx.main("storing task", apply_task_to_panel, plan, task, None)
    uploaded = 0
    if plan.items:
        report = yield from transfer.upload_items(
            ctx, task["task_id"], plan.items, skip_unchanged=plan.skip_unchanged
        )
        uploaded = report.done
    return {"task_id": task["task_id"], "uploaded": uploaded}


def cfd_clean_script(ctx, plan):
    task_id = (plan.settings.task_id or "").strip()
    ctx.job.set_task_id(task_id)
    if not task_id:
        ctx.log("No task set. Nothing to clean.")
        return {"deleted": 0}
    try:
        task = ctx.call("reading the task", view.get_task, task_id)
    except DoesNotExist:
        ctx.log("Task %s does not exist. Clearing the stored task id." % task_id, level="warning")
        ctx.main("clearing the task", clear_task_panel, plan)
        return {"deleted": 0, "missing": True}

    if view.is_active(task):
        raise JobError(
            "Task %s is still %s. Wait for it to finish, or cancel it, before cleaning."
            % (task_id, task.get("status") or "running")
        )

    items = yield from transfer.list_tree(ctx, task_id)
    targets = [
        item.path for item in items
        if item.kind != "dir" and (plan.keep is None or plan.keep(item.path))
    ]
    if not targets:
        ctx.log("Nothing to clean on task %s" % task_id)
        return {"deleted": 0, "kept": len(items)}

    report = yield from transfer.delete_paths(ctx, task_id, targets, recursive=True)
    ctx.log("deleted %d file(s), %s freed" % (report.done, transfer.human_bytes(report.freed_bytes)))
    return {
        "deleted": report.done,
        "failed": report.failed,
        "freed": report.freed_bytes,
    }


def load_probes_script(ctx, plan):
    ctx.job.set_task_id(plan.task_id)
    items = ctx.call("listing results", plan.list_files)
    items = [item if isinstance(item, transfer.TransferItem) else transfer.TransferItem(**item)
             for item in items or []]
    if not items:
        ctx.log("No result files found", level="warning")
        return {"loaded": 0, "failed": 0}

    report = yield from transfer.download_files(
        ctx, plan.task_id, items,
        on_file=lambda name, payload: ctx.main("applying result", plan.apply, name, payload),
        concurrency=plan.concurrency,
        reader=plan.reader,
    )
    ctx.log("loaded %d file(s), %d failed" % (report.done, report.failed))
    return {"loaded": report.done, "failed": report.failed}


def cfd_monitor_script(ctx, plan):
    task = yield from ctx.await_terminal(plan.task_id, plan.monitor_timeout)
    ctx.main("storing task", apply_task_to_panel, plan, task, None)
    return check_terminal(task)


def cfd_meta_script(ctx, plan):
    operation = plan.operation
    if operation == "login":
        ctx.call("signing in", plan.user.get_token)
        return {"signed_in": True}
    if operation == "refresh":
        ctx.call("refreshing the session", plan.user.refresh_token)
        return {"refreshed": True}
    if operation == "sync":
        result = ctx.call("finding the project and task", view.sync_project_and_task, plan.settings)
        ctx.main("storing the ids", apply_task_to_panel, plan,
                 (result or {}).get("task"), (result or {}).get("project"))
        return result
    if operation == "load_ids":
        ctx.call("loading the ids", view.load_by_ids, plan.settings)
        ctx.main("storing the ids", apply_task_to_panel, plan, None, None)
        return {"task_id": plan.settings.task_id, "project_id": plan.settings.project_id}
    if operation == "cancel":
        ctx.call("cancelling the task", view.cancel_task, plan.task_id)
        return {"cancelled": plan.task_id}
    raise JobError("Unknown meta operation: %s" % operation)


# -- submission helpers ----------------------------------------------------

def submit_run(label, plan, on_done=None, on_error=None):
    return jobs.submit(
        kind=plan.kind, label=label, script=cfd_run_script, plan=plan,
        dedupe_key=jobs.write_key(), user=clone_user(),
        on_done=on_done, on_error=on_error,
    )


def submit_probe(label, plan, on_done=None):
    return jobs.submit(
        kind=plan.kind, label=label, script=cfd_probe_script, plan=plan,
        dedupe_key=jobs.write_key(), user=clone_user(), on_done=on_done,
    )


def submit_upload(label, plan):
    return jobs.submit(
        kind=plan.kind, label=label, script=cfd_upload_script, plan=plan,
        dedupe_key=jobs.write_key(), user=clone_user(),
    )


def submit_clean(label, plan):
    return jobs.submit(
        kind=plan.kind, label=label, script=cfd_clean_script, plan=plan,
        dedupe_key=jobs.write_key(), user=clone_user(),
    )


def submit_load(label, plan):
    return jobs.submit(
        kind=plan.kind, label=label, script=load_probes_script, plan=plan,
        dedupe_key=(plan.kind, plan.task_id, plan.key), user=clone_user(),
    )


def submit_meta(label, plan):
    return jobs.submit(
        kind=plan.kind, label=label, script=cfd_meta_script, plan=plan,
        dedupe_key=(plan.kind, plan.operation), user=plan.user or clone_user(),
    )


def submit_monitor(label, plan):
    plan.user = plan.user or clone_user()
    return jobs.submit(
        kind=plan.kind, label=label, script=cfd_monitor_script, plan=plan,
        dedupe_key=(plan.kind, plan.task_id), user=plan.user,
    )


# -- re-attaching after a file load ---------------------------------------

def resume_monitor(scene):
    """Start a monitor job for a task the saved file says is still running."""
    panel = scene.Compute.CFD.task
    if not getattr(panel, "resume_monitor", True):
        return None
    task_id = str(getattr(panel, "last_job_task_id", "") or panel.task_id or "")
    if not task_id:
        return None
    try:
        saved = json.loads(panel.task_data or "{}")
    except ValueError:
        saved = {}
    if view.is_terminal(saved):
        return None
    if jobs.active("cfd.monitor"):
        return None

    settings = jobs.from_scene(scene)
    plan = MonitorPlan(settings=settings, task_id=task_id)
    label = "Monitoring %s" % (panel.task_name or task_id)
    logger.info("Re-attaching to task %s after the file load" % task_id)
    plan.user = clone_user(login=False)
    return submit_monitor(label, plan)
