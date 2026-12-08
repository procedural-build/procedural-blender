###########################################################
# Blender Addon for Procedural Cloud-based Design Tools
# Copyright (C) 2021, Procedural
# License : procedural.build license
# Version : 1.2
# Web     : www.procedural.build
###########################################################


import bpy
import json
from procedural_compute.core import jobs
from procedural_compute.core.jobs.transfer import human_bytes
from procedural_compute.core.utils import make_tuples

import logging
logger = logging.getLogger(__name__)


def mutating_busy():
    """True while a run, upload or clean holds this scene."""
    try:
        return jobs.mutating_active()
    except Exception:
        return False


def progress_text(row):
    text = row.phase or row.state.value
    if row.progress_total:
        text = "%s  %d/%d" % (text, row.progress_done, row.progress_total)
        if row.bytes_total:
            text = "%s — %s / %s" % (
                text, human_bytes(row.bytes_done), human_bytes(row.bytes_total)
            )
    elif row.bytes_total:
        text = "%s — %s / %s" % (
            text, human_bytes(row.bytes_done), human_bytes(row.bytes_total)
        )
    return text


def draw_jobs(layout):
    """The Jobs box: read-only snapshots, never live state in the scene."""
    try:
        rows = jobs.snapshot()
    except Exception:
        return
    if not rows:
        return

    box = layout.box()
    box.row().label(text="Jobs", icon='TIME')
    for row in rows[-6:]:
        column = box.column(align=True)
        title = "%s — %s" % (row.label, progress_text(row))
        column.label(text=title, icon={
            "DONE": 'CHECKMARK', "FAILED": 'ERROR',
            "CANCELLED": 'CANCEL', "WAITING": 'SORTTIME',
        }.get(row.state.value, 'PLAY'))
        detail = []
        if row.task_id:
            detail.append("task %s" % row.task_id)
        if row.detail and row.detail != row.phase:
            detail.append(str(row.detail))
        detail.append("%d:%02d" % (row.elapsed // 60, row.elapsed % 60))
        column.label(text="  ".join(detail))
        if row.error:
            column.label(text=row.error, icon='ERROR')

        buttons = column.row(align=True)
        if not row.terminal:
            op = buttons.operator("scene.compute_operators_cfd", text="Stop")
            op.command = "cancel_job"
            op.job_id = row.id
            op = buttons.operator("scene.compute_operators_cfd", text="Cancel Run…")
            op.command = "cancel_job"
            op.job_id = row.id
            op.cancel_server = True
        else:
            op = buttons.operator("scene.compute_operators_cfd", text="Dismiss")
            op.command = "dismiss_job"
            op.job_id = row.id
        if row.task_id:
            op = buttons.operator("scene.compute_operators_cfd", text="Open in Browser")
            op.command = "open_in_browser"
    return box

THRESHOLDS = {
    "NEN-8100": [
        {"field": "sitting long", "value": 5},
        {"field": "sitting short", "value": 5},
        {"field": "walking leisurely", "value": 5},
        {"field": "walking fast", "value": 5},
        {"field": "uncomfortable", "value": 5}
    ],
    "Davenport": [
        {"field": "sitting long", "value": 3.6},
        {"field": "sitting short", "value": 5.3},
        {"field": "walking leisurely", "value": 7.6},
        {"field": "walking fast", "value": 9.8},
        {"field": "uncomfortable", "value": 9.8},
        {"field": "dangerous", "value": 15.1}
    ],
    "LawsonLDDC": [
        {"field": "frequent sitting", "value": 2.5},
        {"field": "occasional sitting", "value": 4},
        {"field": "standing", "value": 6},
        {"field": "walking", "value": 8},
        {"field": "uncomfortable", "value": 8},
        {"field": "unsafe", "value": 15}
    ],
    "Lawson2001": [
        {"field": "sitting", "value": 4},
        {"field": "standing", "value": 6},
        {"field": "strolling", "value": 8},
        {"field": "business_walking", "value": 10},
        {"field": "uncomfortable", "value": 10},
        {"field": "unsafe_frail", "value": 15},
        {"field": "unsafe_all", "value": 20}
    ]
}

def set_thresholds(self, context):
    logger.info(f"Setting thresholds from preset: {self.preset_thresholds}")
    _thresholds = THRESHOLDS.get(self.preset_thresholds, None) or THRESHOLDS["Lawson2001"]
    self.thresholds = json.dumps(_thresholds)


class SCENE_PROPS_COMPUTE_CFDControl(bpy.types.PropertyGroup):

    items_list = make_tuples(["firstTime", "latestTime", "startTime"])
    startFrom: bpy.props.EnumProperty(name="startFrom", items=items_list, description="startFrom", default="latestTime")

    items_list = make_tuples(["endTime", "nextWrite", "writeNow", "noWriteNow"])
    stopAt: bpy.props.EnumProperty(name="stopAt", items=items_list, description="stopAt", default="endTime")

    items_list = make_tuples(["timeStep", "runTime", "adjustableRunTime", "cpuTime", "clockTime"])
    writeControl: bpy.props.EnumProperty(name="writeControl", items=items_list, description="writeControl", default="timeStep")

    items_list = make_tuples(["ascii", "binary"])
    writeFormat: bpy.props.EnumProperty(name="writeFormat", items=items_list, description="writeFormat", default="ascii")

    items_list = make_tuples(["compressed", "uncompressed"])
    writeCompression: bpy.props.EnumProperty(name="writeCompression", items=items_list, description="writeCompression", default="uncompressed")

    items_list = make_tuples(["general", "scientific", "fixed"])
    timeFormat: bpy.props.EnumProperty(name="timeFormat", items=items_list, description="timeFormat", default="general")

    adjustTimeStep: bpy.props.BoolProperty(name="adjustTimeStep", description="Variable Time Step", default=False)
    maxCo: bpy.props.FloatProperty(name="maxCo", description="maxCo", default=0.5, precision=2)

    basic: bpy.props.BoolProperty(name="basicMesh", description="Basic Run", default=True)
    startTime: bpy.props.FloatProperty(name="startTime", description="startTime", default=0.0)
    endTime: bpy.props.FloatProperty(name="endTime", description="endTime", default=500.0)
    deltaT: bpy.props.FloatProperty(name="deltaT", description="deltaT", default=1, precision=3)
    writeInterval: bpy.props.FloatProperty(name="writeInterval", default=50, description="writeInterval")
    purgeWrite: bpy.props.IntProperty(name="purgeWrite", default=2, description="purgeWrite")
    timePrecision: bpy.props.IntProperty(name="timePrecision", default=6, description="timePrecision")
    runTimeModifiable: bpy.props.BoolProperty(name="runTimeModifiable", description="runTimeModifiable", default=True)
    solveFlow: bpy.props.BoolProperty(name="solveFlow", description="solveFlow", default=False)
    controlLibs: bpy.props.StringProperty(name="RunTimeLibs", default="libFanDirectionalPatchField.so", maxlen=248, description="Runtime Include Libraries (comma separated)")

    writePrecision: bpy.props.IntProperty(name="writePrecision", default=6, description="writePrecision")

    n_angles: bpy.props.IntProperty(name="nAngles", default=16, description="Number of Angles for VWT")
    iters_n: bpy.props.IntProperty(name="itersN", default=0, description="Number of iterations for follow-on (series) simulations.  Set to zero to equal endTime")

    # Properties for the wind threshold
    epw_file: bpy.props.StringProperty(name="epwFile", default="//weather.epw", description="Path to where the EPW file is located.")
    preset_thresholds: bpy.props.EnumProperty(name="startFrom", items=make_tuples([i for i in THRESHOLDS.keys()] + ["Custom"]), description="Preset thresholds", default="Lawson2001", update=set_thresholds)
    thresholds: bpy.props.StringProperty(name="thresholds", default=json.dumps(THRESHOLDS["Lawson2001"]), description="Thresholds for different wind comfort categories. Input should be valid JSON.")
    north_angle: bpy.props.FloatProperty(name="northAngle", default=0.0, description="The angle to true north RELATIVE to the model orientation")
    threshold_cpus: bpy.props.IntProperty(name="thresholdCPUs", default=8, description="CPUs to use")
    threshold_patch: bpy.props.StringProperty(name="thresholdPatch", default="MinZ", description="Patch sampled when no probe object is set")
    threshold_offset: bpy.props.FloatProperty(name="thresholdOffset", default=1.2, description="Height above the sampled patch, in metres")
    threshold_out_dir: bpy.props.StringProperty(name="thresholdOutDir", default="results/urbanComfort", description="Task folder that receives the threshold results")

    def drawMenu(self, layout):
        sc = bpy.context.scene
        busy = mutating_busy()
        split = layout.split()

        layout.row().prop(self, "endTime")
        row = layout.row()
        row.enabled = not busy
        row.operator("scene.compute_operators_cfd", text="Run Solver").command = "run_solver"

        box = layout.box()
        box.row().label(text="Virtual Wind Tunnel")
        split = box.split()
        split.column().prop(self, "n_angles")
        split.column().prop(self, "endTime")
        split.column().prop(self, "iters_n")
        row = box.row()
        row.enabled = not busy
        row.operator("scene.compute_operators_cfd", text="Run Wind Tunnel").command = "run_wind_tunnel"

        box = layout.box()
        box.row().label(text="Probe VWT on Selected")
        row = box.row()
        row.enabled = not busy
        row.operator("scene.compute_operators_cfd", text="Probe VWT on Selected").command = "probe_vwt"

        box = layout.box()
        box.row().label(text="Wind Threshold")
        box.row().prop(self, "epw_file")
        box.row().prop(self, "preset_thresholds")
        box.row().prop(self, "thresholds")
        box.row().prop(self, "north_angle")
        split = box.split()
        split.column().prop(self, "threshold_patch")
        split.column().prop(self, "threshold_offset")
        box.row().prop(self, "threshold_out_dir")
        split = box.split()
        split.column().prop(self, "threshold_cpus")
        row = split.column().row()
        row.enabled = not busy
        row.operator("scene.compute_operators_cfd", text="Run Wind Thresholds").command = "run_wind_thresholds"

        #layout.row().prop(self, "stopAt", expand=False)
        #row = layout.row()
        #row.operator("scene.cfdoperators", text="Write controlDict").command = "write_control_dict"

        '''
        if self.basic:
            row = layout.row()
            row.operator("scene.cfdoperators", text="Run Case").command = "basicRun"
            row.prop(self, "basic", text="Basic Run")
        else:
            layout.row().prop(self, "basic", text="Basic Run")
            row = layout.row()
            row.operator("scene.cfdoperators", text="decomposePar").command = "decomposePar"
            row.operator("scene.cfdoperators", text="Run Case").command = "runFoamCase"
            row.operator("scene.cfdoperators", text="reconstructPar").command = "reconstructPar"

        split = layout.split()
        col = split.column()
        col.prop(self, "startFrom", expand=False)
        col.prop(self, "stopAt", expand=False)
        col = split.column()
        col.prop(self, "startTime")
        col.prop(self, "endTime")

        row = layout.row()
        row.prop(self, "adjustTimeStep")
        if not self.adjustTimeStep:
            row.prop(self, "deltaT")
        else:
            row.prop(self, "maxCo")
            row.prop(self, "deltaT", text='maxDeltaT')

        row = layout.row()
        row.prop(self, "writeControl", expand=False)
        row.prop(self, "writeFormat", expand=False)

        row = layout.row()
        row.prop(self, "writeInterval")
        row.prop(self, "purgeWrite")

        row = layout.row()
        row.prop(self, "writePrecision")
        row.prop(self, "writeCompression", expand=False)

        row = layout.row()
        row.prop(self, "timeFormat", expand=False)
        row.prop(self, "timePrecision")
        layout.row().prop(self, "runTimeModifiable")
        if "ageing" in sc.Compute.CFD.solver.name:
            layout.row().prop(self, "solveFlow")
        '''

    def getText(self):
        sc = bpy.context.scene
        t = ""
        t += "application        %s;\n\n"%(sc.Compute.CFD.solver.name)
        t += "startFrom          %s;\n\n"%(self.startFrom)
        t += "startTime          %f;\n\n"%(self.startTime)
        t += "stopAt             %s;\n\n"%(self.stopAt)
        t += "endTime            %f;\n\n"%(self.endTime)
        t += "deltaT             %f;\n\n"%(self.deltaT)
        if sc.Compute.CFD.control.adjustTimeStep:
            t += "adjustTimeStep     yes;\n\n"
            t += "maxCo              %f;\n\n"%(self.maxCo)
            t += "maxDeltaT          %f;\n\n"%(self.deltaT)
        t += "writeControl       %s;\n\n"%(self.writeControl)
        t += "writeInterval      %f;\n\n"%(self.writeInterval)
        t += "purgeWrite         %i;\n\n"%(self.purgeWrite)
        t += "writeFormat        %s;\n\n"%(self.writeFormat)
        t += "writePrecision     %i;\n\n"%(self.writePrecision)
        t += "writeCompression   %s;\n\n"%(self.writeCompression)
        t += "timeFormat         %s;\n\n"%(self.timeFormat)
        t += "timePrecision      %i;\n\n"%(self.timePrecision)
        t += "runTimeModifiable  %s;\n\n"%(str(self.runTimeModifiable).lower())
        # Added strings for ageingScalarTransportFoam
        #if "ageing" in sc.Compute.CFD.solver.name:
        #    t += "solveFlow %s;"%(str(self.solveFlow).lower())
        # Write the added user-defined libraries
        libs = []
        #if "buoyant" in sc.Compute.CFD.solver.name:
        #    libs.append("\"libcompressibleTurbulenceModel.so\"")
        #if getNumberOfPatchType('outletMappedUniformInlet') > 0 or getNumberOfPatchType('swirl') > 0:
        #    libs.append("\"libFvPatchFieldsODS.so\"")
        t += "libs ( %s );\n"%(" ".join(libs))
        # Append information that is in controlDict.append
        if 'controlDict.append' in bpy.data.texts:
            t += bpy.data.texts['controlDict.append'].as_string()
        return t


bpy.utils.register_class(SCENE_PROPS_COMPUTE_CFDControl)
