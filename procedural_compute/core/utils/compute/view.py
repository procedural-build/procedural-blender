"""Compute gateway resources: projects, tasks, and task files.

The gateway is the serverless API. A task submit starts a run. Case files
and the MagPy ``config.json`` are written onto that task with the file API.
"""

from urllib import request as Req
import json
import logging
import time

from .exceptions import DoesNotExist, MultipleObjectsReturned, RequestError, TaskBusy
from .auth import DEFAULT_TIMEOUT, UPLOAD_TIMEOUT
from .context import current_user

logger = logging.getLogger(__name__)

# The direct file endpoint rejects payloads over this size; anything larger
# needs the staged upload-url -> PUT -> import route.
FILE_SIZE_CAP_BYTES = 10 * 1024 * 1024


INSTANCE_TYPES = (
    "c7i.2xlarge",
    "c7i.4xlarge",
    "c7i.8xlarge",
    "c7i.16xlarge",
    "c6i.2xlarge",
    "c6i.4xlarge",
    "c6i.8xlarge",
    "r7i.2xlarge",
    "r7i.4xlarge",
)

_PIPELINE_CMDS = {"pipeline", "wind_tunnel", "run_wind_tunnel", "run_wind_thresholds"}

_TERMINAL_STATUSES = frozenset({"COMPLETED", "FAILED", "CANCELLED"})

# Gateway responses that are worth retrying while a run is being polled
_TRANSIENT_STATUSES = frozenset({429, 500, 502, 503, 504})


class GenericViewSet():
    """Small REST helper kept for callers that already hold a base path."""

    def __init__(self, base_path):
        self.base_path = base_path

    def object_path(self, object_id):
        base = self.base_path if self.base_path.endswith("/") else self.base_path + "/"
        if object_id is None:
            return self.base_path
        return "%s%s" % (base, object_id)

    def list(self, query_params=None):
        return _user().request("GET", self.base_path, query_params=query_params)

    def retrieve(self, object_id, query_params=None):
        return _user().request("GET", self.object_path(object_id), query_params=query_params)

    def create(self, data, raw=False):
        return _user().request("POST", self.base_path, data=data, raw=raw)

    def update(self, object_id, data, query_params=None, raw=False):
        return _user().request(
            "PUT", self.object_path(object_id), data=data, query_params=query_params, raw=raw
        )

    def partial_update(self, object_id, data, query_params=None, raw=False):
        return _user().request(
            "PATCH", self.object_path(object_id), data=data, query_params=query_params, raw=raw
        )

    def delete(self, object_id, query_params=None):
        return _user().request("DELETE", self.object_path(object_id), query_params=query_params)


def _user():
    """The request user for this thread: the panel's on the main thread, a
    job's clone on the control thread (see ``context.py``)."""
    return current_user()


def is_terminal(task):
    """True when the gateway will not change the task on its own again."""
    return str((task or {}).get("status") or "") in _TERMINAL_STATUSES


def is_active(task):
    return not is_terminal(task)


def run_params(settings):
    target = "local" if getattr(settings, "run_local", False) else "aws"
    return {
        "instance_type": getattr(settings, "instance_type", None) or "c7i.2xlarge",
        "num_nodes": int(getattr(settings, "num_nodes", None) or 1),
        "max_runtime_minutes": int(getattr(settings, "max_runtime_minutes", None) or 60),
        "target": target,
    }


def store_project(settings, project):
    number = project.get("number")
    settings.project_name = project.get("name") or ""
    settings.project_number = "" if number is None else str(number)
    settings.project_id = project.get("project_id") or ""
    settings.project_data = json.dumps(project)


def store_task(settings, task, name=None):
    settings.task_name = task.get("name") or name or settings.task_name
    settings.task_id = task.get("task_id") or ""
    settings.task_data = json.dumps(task)


def list_projects():
    body = _user().request("GET", "/v1/project")
    if not isinstance(body, dict):
        return []
    return list(body.get("projects") or [])


def create_project(name):
    return _user().request("POST", "/v1/project", {"name": name})


def patch_project(project_id, **fields):
    return _user().request("PATCH", "/v1/project/%s" % project_id, fields)


def find_or_create_project(name, number=None):
    matches = [project for project in list_projects() if project.get("name") == name]
    if len(matches) > 1:
        raise MultipleObjectsReturned(
            "More than one project is named %s (%s). Enter one project ID in the "
            "Task panel and press Load IDs"
            % (name, ", ".join(project.get("project_id", "") for project in matches))
        )
    project = matches[0] if matches else create_project(name)
    if number is not None and str(project.get("number") or "") != str(number):
        project = patch_project(project["project_id"], number=str(number))
    return project


def ensure_project(settings):
    name = (settings.project_name or "").strip()
    if not name:
        raise Exception("Set a project name first")
    number = (settings.project_number or "").strip() or None
    project = find_or_create_project(name, number)
    store_project(settings, project)
    return project


def list_project_tasks(project_id, status=None):
    params = {"status": status} if status else None
    body = _user().request("GET", "/v1/project/%s/task" % project_id, query_params=params)
    if not isinstance(body, dict):
        return []
    return list(body.get("tasks") or [])


def get_task(task_id):
    try:
        task = _user().request("GET", "/v1/task/%s" % task_id)
    except RequestError as exc:
        if exc.status_code == 404:
            raise DoesNotExist("Task %s was not found" % task_id) from exc
        raise
    if not isinstance(task, dict) or not task.get("task_id"):
        raise DoesNotExist("Task %s was not found" % task_id)
    return task


def poll_task(task_id):
    """Read the task, retrying instead of failing on a transient gateway error."""
    try:
        return get_task(task_id)
    except RequestError as exc:
        if exc.status_code not in _TRANSIENT_STATUSES:
            raise
        logger.info("Retrying task %s after gateway error %s" % (task_id, exc.status_code))
        return None


def patch_task(task_id, **fields):
    return _user().request("PATCH", "/v1/task/%s" % task_id, fields)


def delete_task(task_id):
    return _user().request("DELETE", "/v1/task/%s" % task_id)


def find_named_task(project_id, name):
    if not name:
        return None
    found = []
    for ref in list_project_tasks(project_id):
        task = get_task(ref["task_id"])
        if task.get("name") == name:
            found.append(task)
    if len(found) > 1:
        raise MultipleObjectsReturned(
            "More than one task is named %s (%s). Enter the task ID you want in the "
            "Task panel and press Load IDs"
            % (name, ", ".join(task.get("task_id", "") for task in found))
        )
    if not found:
        raise DoesNotExist("No task named %s" % name)
    found.sort(key=lambda task: task.get("submitted_at") or "")
    return found[-1]


def submit_task(project_id, name, task_type="cfd", instance_type="c7i.2xlarge",
                num_nodes=1, max_runtime_minutes=60, target="aws"):
    created = _user().request(
        "POST",
        "/v1/project/%s/task" % project_id,
        {
            "task_type": task_type,
            "instance_type": instance_type,
            "num_nodes": int(num_nodes),
            "max_runtime_minutes": int(max_runtime_minutes),
            "target": target,
        },
    )
    task_id = created.get("task_id")
    if name:
        return patch_task(task_id, name=name)
    return get_task(task_id)


def put_task_file(task_id, path, payload, timeout=None):
    relative = path.strip("/")
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    return _user().request(
        "PUT", "/v1/task/%s/file/%s" % (task_id, relative), payload, raw=True,
        timeout=UPLOAD_TIMEOUT if timeout is None else timeout,
    )


def get_task_file(task_id, path, timeout=None):
    return _user().request(
        "GET", "/v1/task/%s/file/%s" % (task_id, path.strip("/")),
        timeout=UPLOAD_TIMEOUT if timeout is None else timeout,
    )


def delete_task_file(task_id, path, timeout=None):
    return _user().request(
        "DELETE", "/v1/task/%s/file/%s" % (task_id, path.strip("/")),
        timeout=DEFAULT_TIMEOUT if timeout is None else timeout,
    )


def list_task_files(task_id, path="", timeout=None):
    """Return entries as ``{"file", "kind", "size"}`` for one directory.

    The gateway lists one directory at a time. An empty *path* is the task
    root; nested case files are listed by their directory.
    """
    params = {"path": path} if path else None
    body = _user().request(
        "GET", "/v1/task/%s/file" % task_id, query_params=params,
        timeout=DEFAULT_TIMEOUT if timeout is None else timeout,
    )
    entries = body.get("entries") or [] if isinstance(body, dict) else []
    return [
        {"file": entry.get("name") or "", "kind": entry.get("kind"), "size": entry.get("size")}
        for entry in entries
    ]


def recursive_task_tree(task_id, path=""):
    """The whole tree in one request, with a ``truncated`` flag."""
    params = {"recursive": "true"}
    if path:
        params["path"] = path
    body = _user().request(
        "GET", "/v1/task/%s/file" % task_id, query_params=params, timeout=DEFAULT_TIMEOUT
    )
    if not isinstance(body, dict):
        return {"entries": [], "truncated": False}
    root = str(path or "").strip("/")
    entries = []
    for entry in body.get("entries") or []:
        item = dict(entry)
        name = str(item.get("path") or item.get("name") or item.get("file") or "")
        if not item.get("path") and name:
            item["path"] = "%s/%s" % (root, name) if root else name
        entries.append(item)
    return {"entries": entries, "truncated": bool(body.get("truncated"))}


def bulk_delete_task_files(task_id, paths, recursive=True, ignore_missing=True):
    return _user().request(
        "POST",
        "/v1/task/%s/file/delete" % task_id,
        {
            "paths": list(paths),
            "recursive": bool(recursive),
            "ignore_missing": bool(ignore_missing),
        },
        timeout=DEFAULT_TIMEOUT,
    )


def create_upload_url(task_id, path, size, sha256=""):
    return _user().request(
        "POST",
        "/v1/task/%s/file/upload-url" % task_id,
        {"path": path, "size": int(size), "sha256": sha256 or ""},
        timeout=DEFAULT_TIMEOUT,
    )


def import_staged_file(task_id, key, path, **options):
    body = {"key": key, "path": path}
    body.update(options)
    return _user().request(
        "POST", "/v1/task/%s/file/import" % task_id, body, timeout=UPLOAD_TIMEOUT
    )


def put_presigned(url, payload, size=None, timeout=UPLOAD_TIMEOUT):
    """PUT bytes (or a file object) to a presigned S3 URL, without our auth."""
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    headers = {}
    if size is not None:
        headers["Content-Length"] = str(int(size))
    request = Req.Request(url, method="PUT", data=payload, headers=headers)
    with Req.urlopen(request, timeout=timeout) as response:
        return getattr(response, "status", 200)


def payload_size(payload, size=None):
    if size is not None:
        return int(size)
    try:
        return len(payload)
    except TypeError:
        pass
    position = payload.tell()
    payload.seek(0, 2)
    found = payload.tell()
    payload.seek(position)
    return found


def upload_file(task_id, path, payload, transport=None, size=None, timeout=None):
    """Write one case file, choosing the direct or the staged transport."""
    size = payload_size(payload, size)
    if transport is None:
        transport = "direct"
        if size > FILE_SIZE_CAP_BYTES:
            from ...jobs import capabilities
            if capabilities.has("file_upload_url"):
                transport = "staged"

    if transport == "direct":
        if hasattr(payload, "read"):
            payload = payload.read()
        return put_task_file(task_id, path, payload, timeout=timeout)

    if not size:
        raise RequestError("Cannot stage an empty upload for %s" % path)
    created = create_upload_url(task_id, path, size)
    if not isinstance(created, dict) or not (created.get("url") or created.get("upload_url")):
        raise RequestError("The gateway did not return an upload URL for %s" % path)
    url = created.get("url") or created.get("upload_url")
    key = created.get("key") or ""
    put_presigned(url, payload, size=size, timeout=UPLOAD_TIMEOUT if timeout is None else timeout)
    return import_staged_file(task_id, key, path, overwrite=True)


def cancel_task(task_id):
    """Ask the gateway to tear the task down. This destroys its work."""
    return _user().request("POST", "/v1/task/%s/cancel" % task_id, timeout=DEFAULT_TIMEOUT)


def list_task_tree(task_id, path=""):
    """Return the relative paths of every file under *path*."""
    found = []
    for entry in list_task_files(task_id, path):
        name = entry.get("file") or ""
        child = "%s/%s" % (path, name) if path else name
        if entry.get("kind") == "dir":
            found.extend(list_task_tree(task_id, child))
        elif name:
            found.append(child)
    return found


def post_task_config(task_id, config):
    """Store *config* on the task row and write ``config.json`` onto the task."""
    return _user().request("POST", "/v1/task/%s/config" % task_id, {"config": config})


def prepare_magpy_config(task_id, config, num_nodes, target="local"):
    """Shape a MagPy ``config.json`` for ``magpy -c /mnt/cluster/config.json``.

    A local run gets its ``machine_info`` from the gateway, which takes the
    core count from ``cpus``. A fleet run names the master it already has.
    """
    prepared = dict(config or {})
    cmd = prepared.get("cmd") or ""
    if cmd.startswith("cfd.io.tasks."):
        prepared["cmd"] = cmd.rsplit(".", 1)[-1]
    prepared.setdefault("case_dir", "foam")
    prepared.pop("task_id", None)
    if (
        prepared.get("cmd") in _PIPELINE_CMDS
        and "machine_info" not in prepared
        and target != "local"
    ):
        prepared["machine_info"] = [{"ip": "localhost", "cpus": int(num_nodes)}]
    prepared.pop("sleep_on_exit", None)
    return prepared


def files_ready(task_id):
    """Tell the gateway the case files are uploaded and a local run may start."""
    return _user().request("POST", "/v1/task/%s/files-ready" % task_id)


def wait_until_finished(task, timeout=6 * 60 * 60, poll=2.0, report_every=60.0, on_poll=None):
    """Block until the run finishes and return the updated task.

    The wait is logged once a minute rather than once per poll, so a long run
    states its status and how long it has been waiting without flooding the
    console. A status that never changes means no runner is executing the
    task, which the log makes visible.
    """
    task_id = str(task["task_id"])
    remaining = timeout
    waited = 0.0
    reported = 0.0
    while str(task.get("status") or "") not in _TERMINAL_STATUSES:
        if remaining <= 0:
            raise Exception(
                "Task %s did not finish within %s minutes (status %s). Check that a "
                "compute-runner is running, then start the step again."
                % (task_id, int(timeout / 60), task.get("status"))
            )
        time.sleep(poll)
        remaining -= poll
        waited += poll
        if waited - reported >= report_every:
            reported = waited
            logger.info(
                "Waiting for task %s (status %s, %d minutes elapsed)"
                % (task_id, task.get("status"), int(waited / 60))
            )
        updated = poll_task(task_id)
        if updated is not None:
            task = updated
        if on_poll is not None:
            on_poll(task, waited)
    return task


def requeue_when_finished(task, name, config, timeout=6 * 60 * 60, poll=2.0):
    """Queue another run of *task* and return the updated task.

    A local task is one container run. The case directory is kept, so the
    mesh, solver and control steps write into the same case. A run that is
    still waiting or running is allowed to finish first.
    """
    task_id = str(task["task_id"])
    if str(task.get("target") or "") != "local":
        raise DoesNotExist("Task %s is not a local run" % task_id)
    wait_until_finished(task, timeout=timeout, poll=poll)
    return _user().request("POST", "/v1/task/%s/requeue" % task_id, {"name": name, "config": config})


def wait_for_task(task, timeout=6 * 60 * 60, poll=2.0):
    """Block until the run finishes and return the updated task."""
    return wait_until_finished(task, timeout=timeout, poll=poll)


def reusable_task(settings):
    """Return the stored local task when another run may use it, else None."""
    task_id = (settings.task_id or "").strip()
    if not task_id:
        return None
    try:
        task = get_task(task_id)
    except DoesNotExist:
        return None
    if str(task.get("target") or "") != "local":
        return None
    return task


def reusable_named_task(settings, project_id, name):
    """A local task already stored under *name*, so a run reuses its case.

    Reloading a blend file drops the stored task id, and submitting again would
    create a second task with the same name. Two tasks can share a name, so the
    lookup raises instead of guessing; the panel task id then picks one.
    """
    if not name or run_params(settings)["target"] != "local":
        return None
    try:
        task = find_named_task(project_id, name)
    except DoesNotExist:
        return None
    if str(task.get("target") or "") != "local":
        return None
    return task


def load_by_ids(settings):
    """Fill the panel from the task id, or the project id, typed into it.

    Duplicate names make the name lookups ambiguous, so both ids can be entered
    by hand. A task id wins and also selects the project it belongs to.
    """
    task_id = (getattr(settings, "task_id", "") or "").strip()
    project_id = (getattr(settings, "project_id", "") or "").strip()

    if task_id:
        task = get_task(task_id)
        store_task(settings, task)
        project_id = str(task.get("project_id") or task.get("pid") or "") or project_id

    if project_id:
        project = next(
            (item for item in list_projects() if item.get("project_id") == project_id),
            None,
        )
        if project is not None:
            store_project(settings, project)
        else:
            settings.project_id = project_id
    return settings


def ensure_case_task(settings, name="geometry", task_type="cfd"):
    """Create the local case task when there is none, without queueing a run.

    Uploading geometry before any run needs a working directory. A local task
    that has never been started waits in ``awaiting_files``; the next run
    step replaces its config and marks it ready.
    """
    name = (getattr(settings, "task_name", "") or "").strip() or name
    task = reusable_task(settings)
    if task is not None:
        store_task(settings, task, name)
        return task
    params = run_params(settings)
    if params["target"] != "local":
        raise Exception("Set a task name and run a CFD step first")
    project = ensure_project(settings)
    task = submit_task(project["project_id"], name=name, task_type=task_type, **params)
    prepared = prepare_magpy_config(
        task["task_id"],
        {"cmd": "pipeline", "case_dir": "foam", "commands": []},
        params["num_nodes"],
    )
    post_task_config(task["task_id"], prepared)
    store_task(settings, task, name)
    return task


def _awaiting_files(task):
    """True for a local task that was submitted but never marked ready."""
    return (
        str(task.get("status") or "") == "QUEUED"
        and str(task.get("local_phase") or "") == "awaiting_files"
    )


def launch_task(settings, name, config, task_type="cfd", upload=None, wait=True,
                ready=None, on_project=None):
    """Start a run on the stored task, or on a new one.

    One task holds one case. The first call submits it; later calls queue the
    same task again so mesh and solver files from earlier steps stay in the
    case. The task keeps the case name (``task_name``), so the next press of
    "Get or Create" finds the same case. *upload(task)* writes the case files
    before the task is marked ready, which is the order the runner needs.

    With ``wait=False`` a reused task that is still running raises
    :class:`TaskBusy` instead of blocking; the job waits and retries. With
    ``ready=False`` the caller uploads asynchronously and marks the files
    ready itself, which is what keeps the gateway order config -> uploads ->
    files-ready on the job's terms.
    """
    project = ensure_project(settings)
    if on_project is not None:
        on_project(project)
    params = run_params(settings)
    case_name = (getattr(settings, "task_name", "") or "").strip() or name
    task = reusable_task(settings)
    if task is None:
        task = reusable_named_task(settings, project["project_id"], case_name)
    if task is not None:
        prepared = prepare_magpy_config(task["task_id"], config, params["num_nodes"], params["target"])
        if _awaiting_files(task):
            post_task_config(task["task_id"], prepared)
        else:
            if not wait and not is_terminal(task):
                raise TaskBusy(task)
            task = requeue_when_finished(task, None, prepared)
    else:
        task = submit_task(project["project_id"], name=case_name, task_type=task_type, **params)
        prepared = prepare_magpy_config(task["task_id"], config, params["num_nodes"], params["target"])
        post_task_config(task["task_id"], prepared)
    store_task(settings, task, case_name)
    if upload is not None:
        upload(task)
    if ready is None:
        ready = params["target"] == "local"
    if ready:
        files_ready(task["task_id"])
    return task


def sync_project_and_task(settings):
    """Find or create the project, and remember a task that already has this name.

    Submitting a task starts a billed run, so this does not create one. Run
    and upload actions submit when they need a working directory.
    """
    project = ensure_project(settings)
    name = (settings.task_name or "").strip()
    task = None
    if name:
        try:
            task = find_named_task(project["project_id"], name)
        except DoesNotExist:
            task = None
        if task is not None:
            store_task(settings, task, name)
    return {"project": project, "task": task}
