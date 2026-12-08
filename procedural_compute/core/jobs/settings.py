"""A plain snapshot of the scene settings a job may read off the main thread.

The gateway helpers duck-type their settings argument, so the snapshot is
passed to them unchanged. ``bpy`` is imported lazily inside
:func:`from_scene` and :func:`apply_to_scene`.
"""

from __future__ import annotations

from dataclasses import dataclass, fields

# Copied back into the panel when a job finishes.
TASK_FIELDS = ("task_name", "task_id", "task_data")
PROJECT_FIELDS = ("project_id", "project_data")


@dataclass
class RunSettings:
    project_name: str = ""
    project_number: str = ""
    project_id: str = ""
    project_data: str = ""
    task_name: str = ""
    task_id: str = ""
    task_data: str = ""
    run_local: bool = False
    instance_type: str = "c7i.2xlarge"
    num_nodes: int = 1
    max_runtime_minutes: int = 60


_FIELDS = tuple(field.name for field in fields(RunSettings))


def panel_of(scene, name="CFD"):
    """The task property group: ``CFD`` or the core one."""
    compute = scene.Compute
    return compute.CFD.task if name == "CFD" else compute.task


def from_scene(scene=None, panel=None):
    """Copy a task panel into a snapshot. Main thread only."""
    if scene is None:
        import bpy
        scene = bpy.context.scene
    if panel is None:
        panel = panel_of(scene, "CFD")
    snapshot = RunSettings()
    for name in _FIELDS:
        value = getattr(panel, name, getattr(snapshot, name))
        if isinstance(getattr(snapshot, name), bool):
            value = bool(value)
        elif isinstance(getattr(snapshot, name), int):
            value = int(value)
        elif isinstance(getattr(snapshot, name), str):
            value = "" if value is None else str(value)
        setattr(snapshot, name, value)
    return snapshot


def apply_to_scene(settings, scene=None, base_task_id=None, base_project_id=None, panel=None):
    """Write a finished job's ids back into the live panel.

    A task or project id the user typed while the job ran is never
    overwritten: the job only applies its value when the panel still holds
    what the job started from, or is empty.
    """
    if scene is None:
        import bpy
        scene = bpy.context.scene
    if panel is None:
        panel = panel_of(scene, "CFD")

    for name in PROJECT_FIELDS:
        value = getattr(settings, name, "")
        if not value:
            continue
        live = getattr(panel, "project_id", "")
        if name == "project_id" and base_project_id is not None and live and live != base_project_id:
            continue
        setattr(panel, name, value)

    for name in TASK_FIELDS:
        value = getattr(settings, name, "")
        if not value:
            continue
        live = getattr(panel, "task_id", "")
        if base_task_id is not None and live and live != base_task_id:
            continue
        setattr(panel, name, value)
    return panel
