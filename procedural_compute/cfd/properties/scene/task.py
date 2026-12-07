###########################################################
# Blender Addon for Procedural Cloud-based Design Tools
# Copyright (C) 2021, Procedural
# License : procedural.build license
# Version : 1.2
# Web     : www.procedural.build
###########################################################


import bpy
from procedural_compute.core.utils import make_tuples
from procedural_compute.core.utils.compute.view import INSTANCE_TYPES

class SCENE_PROPS_COMPUTE_CFD_Task(bpy.types.PropertyGroup):
    # Project and task name
    project_name: bpy.props.StringProperty(name="Project Name", default='', description="Project name")
    project_number: bpy.props.StringProperty(name="Project Number", default='', description="Project number (optional)")
    project_id: bpy.props.StringProperty(name="Project ID", default='', description="Project ID (edit and press Load IDs to open an existing project)")
    project_data: bpy.props.StringProperty(name="Project data", default='', description="Project data")
    task_name: bpy.props.StringProperty(name="Task Name", default='', description="Task name")
    task_id: bpy.props.StringProperty(name="Task ID", default='', description="Task ID (edit and press Load IDs to open an existing task)")
    task_data: bpy.props.StringProperty(name="Task data", default='', description="Task data")

    decompN: bpy.props.IntVectorProperty(name="Nxyz", description="Splits in XYZ", default=(1, 1, 1), min=1)
    instance_type: bpy.props.EnumProperty(name="Instance", items=make_tuples(list(INSTANCE_TYPES)), default="c7i.2xlarge", description="Fleet instance type")
    num_nodes: bpy.props.IntProperty(name="Nodes", default=1, min=1, description="Fleet size, including the master")
    max_runtime_minutes: bpy.props.IntProperty(name="Max minutes", default=60, min=1, description="Runtime cap used to reserve credits")
    run_local: bpy.props.BoolProperty(name="Run locally", default=False, description="Run the solve on this machine with compute-runner")

    @property
    def ids(self):
        return (self.project_id, self.task_id)

    def drawMenu(self, layout):
        sc = bpy.context.scene

        L = layout.box()
        L.row().label(text="Project/Task")

        L.row().prop(self, "project_name")
        L.row().prop(self, "project_id")

        L.row().prop(self, "task_name")
        L.row().prop(self, "task_id")

        L.row().prop(self, "instance_type")
        split = L.split()
        split.column().prop(self, "num_nodes")
        split.column().prop(self, "max_runtime_minutes")
        L.row().prop(self, "run_local")

        L.row().operator("scene.compute_operators_cfd", text="Get or Create").command = "get_or_create_project_and_task"
        L.row().operator("scene.compute_operators_cfd", text="Load IDs").command = "load_ids"
        L.row().operator("scene.compute_operators_cfd", text="Open in Browser").command = "open_in_browser"

        L.row().prop(self, "decompN")

bpy.utils.register_class(SCENE_PROPS_COMPUTE_CFD_Task)
