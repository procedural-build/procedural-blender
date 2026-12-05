###########################################################
# Blender Addon for Procedural Cloud-based Design Tools
# Copyright (C) 2021, Procedural
# License : procedural.build license
# Version : 1.2
# Web     : www.procedural.build
###########################################################


import bpy
from procedural_compute.core.utils import make_tuples
from procedural_compute.core.utils.compute.auth import USER


class SCENE_PROPS_COMPUTE_CFDPostProc(bpy.types.PropertyGroup):

    # Server login and token properties
    task_case_dir: bpy.props.StringProperty(name="Task case_dir", default='results/VWT', description="Task case_dir (on server)")
    auto_load_probes: bpy.props.BoolProperty(default=True)
    probe_time_dir: bpy.props.StringProperty(name="Probe time dir", default='0.0', description="The time folder to load probe results")
    probe_fields: bpy.props.StringProperty(name="Probe fields", default='Utrans,p', description="Probe these fields")
    probe_object: bpy.props.PointerProperty(type=bpy.types.Object, name="Probe object", description="Object to probe (defaults to the selected objects)")
    probe_at_end: bpy.props.BoolProperty(name="Probe at end", default=True, description="Probe the wind tunnel results at the end of the run")
    load_probe_field: bpy.props.StringProperty(name="Load probe field", default='Utrans', description="Load these fields from the probes")
    probe_min_range: bpy.props.FloatProperty(name="Probe Min Range", default=0.0, description="Probe Min Range")
    probe_max_range: bpy.props.FloatProperty(name="Probe Max Range", default=5.0, description="Probe Max Range")

    matrix_result_case_dir: bpy.props.StringProperty(name="Matrix result dir", default='urbanComfort', description="Case dir that contains matrix results to load (on server)")

    def drawMenu(self, layout):
        is_not_windows = 'Windows' not in bpy.app.build_platform.decode()
        sc = bpy.context.scene

        # Probe points - probe points and wait for result
        box = layout.box()
        row = box.row()
        row.prop(self, "task_case_dir")
        row.prop(self, "probe_time_dir")
        row = box.row()
        row.prop(self, "probe_fields")
        row.prop(self, "auto_load_probes", text="Auto Load")
        row = box.row()
        row.prop(self, "probe_object")
        row.prop(self, "probe_at_end", text="Probe VWT")
        box.row().operator("scene.compute_operators_cfd", text="Probe Selected", ).command = "probe_selected"

        # Loading of the probe results
        box = layout.box()
        row = box.row()
        row.prop(self, "task_case_dir")
        row.prop(self, "probe_time_dir")
        row = box.row()
        row.prop(self, "load_probe_field")
        row = box.row()
        row.prop(self, "probe_min_range")
        row.prop(self, "probe_max_range")
        # Manually load the probe results
        box.row().operator("scene.compute_operators_cfd", text="Load Probes", ).command = "load_probes"
        box.row().operator("scene.compute_operators_cfd", text="Recale selected", ).command = "rescale_selected"

        box = layout.box()
        row = box.row()
        row.prop(self, "matrix_result_case_dir")
        # Manually load the probe results
        box.row().operator("scene.compute_operators_cfd", text="Load Result Matrices", ).command = "load_field_result_matrices"
        box.row().operator("scene.compute_operators_cfd", text="Recale selected", ).command = "rescale_selected"

        # Only use this if you want to pull down the case
        #box = layout.box()
        #box.row().prop(sc.Compute.CFD.system, "caseDir")
        #box.row().operator("scene.compute_operators_cfd", text="Pull folder", ).command = "pull_to_local"

        # Open Paraview
        box = layout.box()
        box.row().operator("scene.compute_operators_cfd", text="Open in Browser").command = "open_in_browser"
        #row.enabled = is_not_windows


bpy.utils.register_class(SCENE_PROPS_COMPUTE_CFDPostProc)
