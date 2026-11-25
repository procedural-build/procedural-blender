"""Compute gateway resources: projects, tasks, and task files.

The gateway is the serverless API. A task submit starts a run. Case files
and the MagPy ``config.json`` are written onto that task with the file API.
"""

import json

from .exceptions import DoesNotExist, MultipleObjectsReturned
from .auth import USER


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
        return USER[0].request("GET", self.base_path, query_params=query_params)

    def retrieve(self, object_id, query_params=None):
        return USER[0].request("GET", self.object_path(object_id), query_params=query_params)

    def create(self, data, raw=False):
        return USER[0].request("POST", self.base_path, data=data, raw=raw)

    def update(self, object_id, data, query_params=None, raw=False):
        return USER[0].request(
            "PUT", self.object_path(object_id), data=data, query_params=query_params, raw=raw
        )

    def partial_update(self, object_id, data, query_params=None, raw=False):
        return USER[0].request(
            "PATCH", self.object_path(object_id), data=data, query_params=query_params, raw=raw
        )

    def delete(self, object_id, query_params=None):
        return USER[0].request("DELETE", self.object_path(object_id), query_params=query_params)


def _user():
    return USER[0]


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
        raise MultipleObjectsReturned("More than one project is named %s" % name)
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
    task = _user().request("GET", "/v1/task/%s" % task_id)
    if not isinstance(task, dict) or not task.get("task_id"):
        raise DoesNotExist("Task %s was not found" % task_id)
    return task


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
        raise MultipleObjectsReturned("More than one task is named %s" % name)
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


def put_task_file(task_id, path, payload):
    relative = path.strip("/")
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    return _user().request("PUT", "/v1/task/%s/file/%s" % (task_id, relative), payload, raw=True)


def get_task_file(task_id, path):
    return _user().request("GET", "/v1/task/%s/file/%s" % (task_id, path.strip("/")))


def delete_task_file(task_id, path):
    return _user().request("DELETE", "/v1/task/%s/file/%s" % (task_id, path.strip("/")))


def list_task_files(task_id):
    """Return root entries as ``{"file", "kind", "size"}``.

    The gateway lists one directory, the task root. Nested case files are
    fetched by the path that was uploaded.
    """
    body = _user().request("GET", "/v1/task/%s/file" % task_id)
    entries = body.get("entries") or [] if isinstance(body, dict) else []
    return [
        {"file": entry.get("name") or "", "kind": entry.get("kind"), "size": entry.get("size")}
        for entry in entries
    ]


def prepare_magpy_config(task_id, config, num_nodes):
    """Shape a MagPy ``config.json`` for ``magpy -c /mnt/cluster/config.json``."""
    prepared = dict(config or {})
    cmd = prepared.get("cmd") or ""
    if cmd.startswith("cfd.io.tasks."):
        prepared["cmd"] = cmd.rsplit(".", 1)[-1]
    prepared.setdefault("case_dir", "foam")
    prepared.pop("task_id", None)
    if prepared.get("cmd") in _PIPELINE_CMDS and "machine_info" not in prepared:
        prepared["machine_info"] = [{"ip": "localhost", "cpus": int(num_nodes)}]
    prepared["sleep_on_exit"] = prepared.get("sleep_on_exit", True)
    return prepared


def files_ready(task_id):
    """Tell the gateway the case files are uploaded and a local run may start."""
    return _user().request("POST", "/v1/task/%s/files-ready" % task_id)


def launch_task(settings, name, config, task_type="cfd"):
    """Submit a run, then write ``config.json`` onto its working directory."""
    project = ensure_project(settings)
    params = run_params(settings)
    task = submit_task(project["project_id"], name=name, task_type=task_type, **params)
    prepared = prepare_magpy_config(task["task_id"], config, params["num_nodes"])
    put_task_file(task["task_id"], "config.json", json.dumps(prepared))
    if params["target"] == "local":
        files_ready(task["task_id"])
    store_task(settings, task, name)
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
