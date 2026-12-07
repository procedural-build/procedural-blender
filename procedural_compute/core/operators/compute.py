###########################################################
# Blender Addon for Procedural Cloud-based Design Tools
# Copyright (C) 2021, Procedural
# License : procedural.build license
# Version : 1.2
# Web     : www.procedural.build
###########################################################


from procedural_compute.core.utils.compute.view import load_by_ids, sync_project_and_task
from procedural_compute.core.utils.compute.auth import USER
from procedural_compute.core.utils.secrets import secure_login
import bpy
import os
import json
import logging
import time

logger = logging.getLogger(__name__)


def get_system_properties():
    _settings = bpy.context.scene.Compute.task
    project_id = _settings.project_id
    task_id = _settings.task_id
    return (project_id, task_id, _settings)


class SCENE_OT_COMPUTE_CORE(bpy.types.Operator):
    bl_label = "Compute CFD Operations"
    bl_idname = "scene.compute_operators_core"
    bl_description = "Compute CFD Operations"

    command: bpy.props.StringProperty(
        name="Command", description="parse String", default="")

    def execute(self, context):
        if hasattr(self, self.command):
            c = getattr(self, self.command)
            c()
        else:
            logger.info(self.command + ": Attribute not found!")
        return {'FINISHED'}

    def invoke(self, context, event):
        self.execute(context)
        return {'FINISHED'}

    def login(self):
        """ Login user with provided details OR credentials from environment variables
        """
        secure_login()

    def refresh(self):
        """ """
        _settings = bpy.context.scene.Compute.auth
        logger.info(f"REFRESHING USER TOKEN: {USER[0].token}")
        USER[0].company_id = _settings.company_id
        USER[0].refresh_token()
        _settings.access_token = USER[0].token
        exp_time = USER[0].token_exp_time
        _settings.expire_time = "" if exp_time is None else "%.02f" % exp_time

    def get_or_create_project_and_task(self):
        _settings = bpy.context.scene.Compute.task
        return sync_project_and_task(_settings)

    def load_ids(self):
        """Open the task and project whose ids are typed in the panel"""
        return load_by_ids(bpy.context.scene.Compute.task)

    def open_in_browser(self):
        auth = bpy.context.scene.Compute.auth
        _settings = bpy.context.scene.Compute.task
        host = auth.host.rstrip("/")
        task_id = _settings.task_id
        url = f"{host}/v1/task/{task_id}" if task_id else f"{host}/v1/project"
        bpy.ops.wm.url_open(url=url)


bpy.utils.register_class(SCENE_OT_COMPUTE_CORE)
