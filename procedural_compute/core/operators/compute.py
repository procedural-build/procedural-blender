###########################################################
# Blender Addon for Procedural Cloud-based Design Tools
# Copyright (C) 2021, Procedural
# License : procedural.build license
# Version : 1.2
# Web     : www.procedural.build
###########################################################


import bpy
import logging

from procedural_compute.core import jobs
from procedural_compute.core.utils.compute.auth import guard_main_thread_io

logger = logging.getLogger(__name__)


def _cfd_jobs():
    """Imported lazily: core must not depend on cfd at import time."""
    from procedural_compute.cfd import jobs as cfd_jobs
    return cfd_jobs


def get_system_properties():
    _settings = bpy.context.scene.Compute.task
    project_id = _settings.project_id
    task_id = _settings.task_id
    return (project_id, task_id, _settings)


def _settings(scene):
    """A plain snapshot of the core task panel."""
    return jobs.from_scene(scene, panel=scene.Compute.task)


class SCENE_OT_COMPUTE_CORE(bpy.types.Operator):
    bl_label = "Compute CFD Operations"
    bl_idname = "scene.compute_operators_core"
    bl_description = "Compute CFD Operations"

    command: bpy.props.StringProperty(
        name="Command", description="parse String", default="")

    def execute(self, context):
        if hasattr(self, self.command):
            c = getattr(self, self.command)
            with guard_main_thread_io():
                c()
        else:
            logger.info(self.command + ": Attribute not found!")
        return {'FINISHED'}

    def invoke(self, context, event):
        return self.execute(context)

    def login(self):
        """Sign in with the panel credentials, or environment variables"""
        scene = bpy.context.scene
        cfd_jobs = _cfd_jobs()
        plan = cfd_jobs.login_plan(scene.Compute.auth, _settings(scene), panel="core")
        cfd_jobs.submit_meta("Signing in", plan)

    def refresh(self):
        """Refresh the access token on a worker; the panel updates on finish"""
        scene = bpy.context.scene
        cfd_jobs = _cfd_jobs()
        plan = cfd_jobs.refresh_plan(scene.Compute.auth, _settings(scene), panel="core")
        cfd_jobs.submit_meta("Refreshing session", plan)

    def get_or_create_project_and_task(self):
        scene = bpy.context.scene
        cfd_jobs = _cfd_jobs()
        plan = cfd_jobs.MetaPlan(settings=_settings(scene), operation="sync", panel="core")
        return cfd_jobs.submit_meta("Finding project and task", plan)

    def load_ids(self):
        """Open the task and project whose ids are typed in the panel"""
        scene = bpy.context.scene
        cfd_jobs = _cfd_jobs()
        plan = cfd_jobs.MetaPlan(settings=_settings(scene), operation="load_ids", panel="core")
        return cfd_jobs.submit_meta("Loading ids", plan)

    def open_in_browser(self):
        auth = bpy.context.scene.Compute.auth
        _task = bpy.context.scene.Compute.task
        host = auth.host.rstrip("/")
        task_id = _task.task_id
        url = f"{host}/v1/task/{task_id}" if task_id else f"{host}/v1/project"
        bpy.ops.wm.url_open(url=url)


bpy.utils.register_class(SCENE_OT_COMPUTE_CORE)
