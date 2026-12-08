###########################################################
# Blender Addon for Procedural Cloud-based Design Tools
# Copyright (C) 2021, Procedural
# License : procedural.build license
# Version : 1.2
# Web     : www.procedural.build
###########################################################


import bpy
import os
import csv
import json
import io
import re

from mathutils import Vector

from procedural_compute.cfd.utils import asciiSTLExport, foamUtils
import procedural_compute.cfd.solvers

from procedural_compute.core import jobs
from procedural_compute.core.jobs.transfer import TransferItem
from procedural_compute.core.utils.compute.auth import guard_main_thread_io
from procedural_compute.core.utils.compute.exceptions import DoesNotExist, RequestError
from procedural_compute.core.utils.compute.view import (
    get_task_file,
    list_task_files,
    list_task_tree,
    put_task_file,
)
from procedural_compute.cfd import jobs as cfd_jobs

from .utils import (
    get_sets_from_objects,
    get_sets_from_selected,
    set_name,
    color_object,
    color_vertices_from_face_attr,
    face_probe_index_map,
    set_face_probe_index_values,
    explode_polygons_to_mesh,
    parse_probe_file,
    probe_fields_from_columns,
)

import logging
logger = logging.getLogger(__name__)

from threading import Lock
thread_lock = Lock()


def get_system_properties():
    _settings = bpy.context.scene.Compute.CFD.task
    solver_properties = bpy.context.scene.Compute.CFD.solver
    control_properties = bpy.context.scene.Compute.CFD.control
    project_id = _settings.project_id
    task_id = _settings.task_id
    return (project_id, task_id, control_properties, solver_properties, _settings)


def resolve_local_task_dir(root, company_id="", task_id="", case_dir=""):
    """Find a task folder under a local compute-runner work directory.

    *root* may be the ``--work-dir`` root, its company folder, or the task
    folder itself. The task folder is the one holding ``results/``, ``foam/``
    and ``work/``, the same tree the file API serves.
    """
    root = os.path.normpath(os.path.expanduser(str(root or "")))
    if not root or not os.path.isdir(root):
        return ""

    task_id = str(task_id or "").strip()
    company_id = str(company_id or "").strip()
    case_dir = str(case_dir or "").strip("/").replace("/", os.sep)

    if task_id and os.path.basename(root) == task_id:
        return root
    if company_id and task_id:
        path = os.path.join(root, company_id, task_id)
        if os.path.isdir(path):
            return path
    if task_id:
        path = os.path.join(root, task_id)
        if os.path.isdir(path):
            return path
        for name in sorted(os.listdir(root)):
            path = os.path.join(root, name, task_id)
            if os.path.isdir(path):
                return path
    if case_dir and os.path.isdir(os.path.join(root, case_dir)):
        return root
    return ""


def blend_directory():
    """The folder the open blend file is saved in"""
    return os.path.dirname(bpy.data.filepath or "")


def resolve_epw_path():
    """The weather file on this machine

    A relative path is read from the blend file's folder. When the file is not
    there, its name is looked up in that same folder: a demo often keeps the
    EPW beside the blend, while the panel may still say ``weather/<name>.epw``.
    """
    control_properties = bpy.context.scene.Compute.CFD.control
    configured = bpy.path.abspath(control_properties.epw_file or "")
    if configured and os.path.isfile(configured):
        return configured

    candidate = os.path.join(blend_directory(), os.path.basename(configured))
    if configured and os.path.isfile(candidate):
        logger.info(f"Reading the weather file from {candidate}")
        return candidate
    raise Exception(
        f"Weather file not found: {configured or '(no EPW set)'}. Set the EPW file "
        "in the Wind Threshold panel"
    )


def is_time_name(name):
    """True for a time directory name, which is a number"""
    try:
        float(name)
    except (TypeError, ValueError):
        return False
    return True


def case_time_names(task_id, case_dir):
    """The numeric time directories of a case, sorted"""
    case_dir = str(case_dir or "").strip("/")
    if not task_id or not case_dir:
        return []
    names = [
        entry.get("file")
        for entry in list_task_files(task_id, case_dir)
        if entry.get("kind") == "dir" and is_time_name(entry.get("file"))
    ]
    return sorted(names, key=float)


def is_wind_tunnel(task_id, case_dir):
    """True when the case carries system/vwtDict, so its times are angles"""
    case_dir = str(case_dir or "").strip("/")
    if not task_id or not case_dir:
        return False
    return any(
        entry.get("file") == "vwtDict"
        for entry in list_task_files(task_id, "%s/system" % case_dir)
        if entry.get("kind") == "file"
    )


def probe_commands(task_id, case_dir, times=None):
    """The postProcessing commands for a case.

    A wind tunnel keeps one time directory per angle, so every angle is
    sampled; any other case only needs its latest time.
    """
    times = case_time_names(task_id, case_dir) if times is None else list(times)
    if not times or not is_wind_tunnel(task_id, case_dir):
        return ["!foamPostProcess -latestTime"]
    return ["!foamPostProcess -time %s" % name for name in times]


def probe_time_overrides(times):
    """Function object time bounds so every angle writes what it samples.

    The wind tunnel controlDict uses ``startFrom latestTime``, so the case's
    begin time is its last angle. A function object starts at that begin time
    by default, which leaves only the last angle written however many are
    sampled.
    """
    values = [float(name) for name in times]
    if not values:
        return {}
    return {"startTime": min(values), "endTime": max(values)}


def download_text(task_id, path):
    """One task file as text. Worker threads only."""
    response = get_task_file(task_id, path)
    data = getattr(response, "read_content", None)
    if data is None:
        data = response
    if isinstance(data, (bytes, bytearray)):
        data = data.decode("utf-8", errors="replace")
    return data


def local_text(local_dir, path):
    """One file from a local case folder as text. Worker threads only."""
    file_path = os.path.join(local_dir, path.replace("/", os.sep))
    with open(file_path, "r") as handle:
        return handle.read()


class SCENE_OT_cfdOperators(bpy.types.Operator):
    bl_label = "Compute CFD Operations"
    bl_idname = "scene.compute_operators_cfd"
    bl_description = "Compute CFD Operations"

    command: bpy.props.StringProperty(name="Command", description="parse String", default="")
    job_id: bpy.props.StringProperty(name="Job ID", description="Job to act on", default="")
    cancel_server: bpy.props.BoolProperty(
        name="Also cancel the task", default=False,
        description="Destroy the run on the server, not just stop following it",
    )

    # Gateway I/O never runs inside execute(); these clean commands are
    # destructive, so they ask first and the job itself stays non-interactive.
    CONFIRM_COMMANDS = {"clean_task", "clean_processor_dirs", "clean_mesh_files"}

    def draw(self, context):
        if self.command == "cancel_job" and self.cancel_server:
            self.layout.label(text="Also destroy the run on the server?")
            self.layout.label(text="This stops the job and cannot be undone.")
        else:
            self.layout.label(text="Delete files from the task? This cannot be undone.")

    def execute(self, context):
        if hasattr(self, self.command):
            logger.info(f"\n\n###### EXECUTING CFD OPERATION: {self.command} ######\n")
            with guard_main_thread_io():
                getattr(self, self.command)(context)
        else:
            logger.info(f"{self.command}: Attribute not found!")
        return{'FINISHED'}

    def invoke(self, context, event):
        if self.command in self.CONFIRM_COMMANDS:
            return context.window_manager.invoke_props_dialog(self, width=420)
        if self.command == "cancel_job" and self.cancel_server:
            return context.window_manager.invoke_props_dialog(self, width=420)
        return self.execute(context)

    # -- session -----------------------------------------------------------

    def login(self, context):
        """Sign in from the panel, or from the environment variables"""
        plan = cfd_jobs.login_plan(
            bpy.context.scene.Compute.auth, jobs.from_scene(context.scene)
        )
        return cfd_jobs.submit_meta("Signing in", plan)

    def refresh(self, context):
        """Refresh the access token without blocking the UI"""
        plan = cfd_jobs.refresh_plan(
            bpy.context.scene.Compute.auth, jobs.from_scene(context.scene)
        )
        return cfd_jobs.submit_meta("Refreshing session", plan)

    def get_or_create_project_and_task(self, context):
        plan = cfd_jobs.MetaPlan(
            settings=jobs.from_scene(context.scene), operation="sync",
        )
        return cfd_jobs.submit_meta("Finding project and task", plan)

    def load_ids(self, context):
        """Open the task and project whose ids are typed in the panel"""
        plan = cfd_jobs.MetaPlan(
            settings=jobs.from_scene(context.scene), operation="load_ids",
        )
        return cfd_jobs.submit_meta("Loading ids", plan)

    def open_in_browser(self, context):
        auth = bpy.context.scene.Compute.auth
        _settings = bpy.context.scene.Compute.CFD.task
        host = auth.host.rstrip("/")
        task_id = _settings.task_id
        url = f"{host}/v1/task/{task_id}" if task_id else f"{host}/v1/project"
        bpy.ops.wm.url_open(url=url)

    # -- jobs box ----------------------------------------------------------

    def cancel_job(self, context):
        """Stop following a job; optionally cancel the run on the server"""
        return jobs.cancel(self.job_id, server=bool(self.cancel_server))

    def dismiss_job(self, context):
        return jobs.dismiss(self.job_id)

    # -- prepared upload payloads -----------------------------------------

    def _force_upload(self):
        _settings = bpy.context.scene.Compute.CFD.task
        return not bool(getattr(_settings, "skip_unchanged", True))

    def prepare_geometry_items(self, context):
        """The main STL plus one STL per refinement region, as payloads."""
        geometry_objects = bpy.context.scene.Compute.CFD.mesh.surface_objects()
        geometry = io.StringIO()
        asciiSTLExport.writeObjectsToFile(geometry, objects=geometry_objects)
        data = geometry.getvalue()
        logger.info("Cast geometry to STL format")
        items = [TransferItem(
            path="foam/constant/triSurface/cfdGeom.stl",
            size=len(data.encode("utf8")),
            payload=data,
        )]
        items.extend(self.prepare_separate_items(context))
        return items

    def _separate_stl(self, obj):
        return obj.Compute.CFD.mesh.makeRefinementRegion or obj.Compute.CFD.mesh.makeCellSet

    def prepare_separate_items(self, context):
        logger.info("Writing refinement regions")
        items = []
        for obj in [obj for obj in bpy.context.visible_objects if self._separate_stl(obj)]:
            name = foamUtils.formatObjectName(obj.name)
            geometry = io.StringIO()
            asciiSTLExport.writeObjectsToFile(geometry, objects=[obj])
            data = geometry.getvalue()
            logger.info(f" - Writing separate stl region: {name}")
            items.append(TransferItem(
                path=f"foam/constant/triSurface/{name}.stl",
                size=len(data.encode("utf8")),
                payload=data,
            ))
        return items

    def prepare_setset_items(self, context):
        cellset_objects = [
            obj for obj in bpy.context.visible_objects if obj.Compute.CFD.mesh.makeCellSet
        ]
        if not cellset_objects:
            return []
        setset_str = ""
        for obj in cellset_objects:
            name = foamUtils.formatObjectName(obj.name)
            setset_str += (
                f'cellSet {name} new surfaceToCell "constant/triSurface/{name}.stl" '
                f'((0 0 0)) true true false 0 0\n'
            )
        return [TransferItem(
            path="foam/cellSets.setSet",
            size=len(setset_str.encode("utf8")),
            payload=setset_str,
        )]

    def prepare_probe_items(self, context, case_dir="foam"):
        items = []
        for probe_set in self.probe_sets(context, required=False):
            name = probe_set.get("name")
            path = self.probe_points_path(name, case_dir)
            data = points_to_bytes(probe_set["points"])
            logger.info(f"Prepared {len(probe_set['points'])} probe points for {name} to {path}")
            items.append(TransferItem(path=path, size=len(data), payload=data))
        return items

    def prepare_epw_items(self, context=None):
        epw_file = resolve_epw_path()
        return [TransferItem(
            path=f"weather/{os.path.basename(epw_file)}",
            size=os.path.getsize(epw_file),
            source=epw_file,
        )]

    def _upload_plan(self, context, items, case_name="geometry"):
        scene = context.scene if context is not None else bpy.context.scene
        settings = jobs.from_scene(scene)
        return cfd_jobs.UploadPlan(
            settings=settings,
            items=items,
            skip_unchanged=not self._force_upload(),
            case_name=case_name,
            base_task_id=settings.task_id,
            base_project_id=settings.project_id,
        )

    # -- uploads -----------------------------------------------------------

    def upload_case_and_probes(self, context):
        """Upload the geometry and the probe points before a run"""
        items = self.prepare_geometry_items(context) + self.prepare_probe_items(context, "foam")
        return cfd_jobs.submit_upload("Uploading case and probes", self._upload_plan(context, items))

    def upload_geometry(self, context):
        items = self.prepare_geometry_items(context)
        return cfd_jobs.submit_upload("Uploading geometry", self._upload_plan(context, items))

    def upload_separate_surfaces(self, context):
        items = self.prepare_separate_items(context)
        return cfd_jobs.submit_upload(
            "Uploading refinement regions", self._upload_plan(context, items)
        )

    def upload_setset(self, context):
        items = self.prepare_setset_items(context)
        if not items:
            return None
        return cfd_jobs.submit_upload("Uploading cell sets", self._upload_plan(context, items))

    def upload_epw(self, context=None):
        items = self.prepare_epw_items(context)
        return cfd_jobs.submit_upload("Uploading weather file", self._upload_plan(context, items))

    def upload_probe_points(self, context, case_dir="foam"):
        items = self.prepare_probe_items(context, case_dir)
        return cfd_jobs.submit_upload("Uploading probe points", self._upload_plan(context, items))

    def upload_epw_and_probes(self, context):
        """Upload the weather file and the probe points the thresholds sample"""
        items = self.prepare_epw_items(context) + self.prepare_probe_items(context, "foam")
        return cfd_jobs.submit_upload("Uploading weather file and probes", self._upload_plan(context, items))

    # -- runs --------------------------------------------------------------

    def _run_plan(self, context, name, config, uploads=(), follow=True, kind="cfd.run"):
        settings = jobs.from_scene(context.scene)
        # The task reserves max_runtime_minutes; give the runner a short grace
        # period after that before the job stops following it.
        monitor_timeout = (int(settings.max_runtime_minutes or 60) + 15) * 60
        queue_timeout = (int(settings.max_runtime_minutes or 60) + 15) * 60
        return cfd_jobs.RunPlan(
            settings=settings,
            name=name,
            config=config,
            uploads=list(uploads),
            follow=follow,
            monitor_timeout=monitor_timeout,
            queue_timeout=queue_timeout,
            base_task_id=settings.task_id,
            base_project_id=settings.project_id,
            kind=kind,
        )

    def _submit_run(self, context, label, name, config, uploads=(), follow=True, on_done=None):
        # Uploads are prepared here, on the main thread: the payloads are
        # bpy data, the PUTs happen on the job.
        items = list(uploads)
        return cfd_jobs.submit_run(
            label, self._run_plan(context, name, config, items, follow=follow), on_done=on_done
        )

    def write_mesh_files(self, context):
        """Upload geometry, then run the mesh dictionary writer on the case."""
        mesh_properties = bpy.context.scene.Compute.CFD.mesh
        return self._submit_run(
            context, "Writing mesh files", "setup mesh",
            {
                "cmd": "write_mesh",
                "case_dir": "foam",
                "base_mesh": mesh_properties.domain_json(),
                "snappyhex_mesh": mesh_properties.snappy_json(),
            },
            uploads=self.prepare_geometry_items(context),
            follow=False,
        )

    def write_solver_files(self, context):
        solver_properties = bpy.context.scene.Compute.CFD.solver
        return self._submit_run(
            context, "Writing solver files", "setup solution",
            {
                "cmd": "write_solution",
                "case_dir": "foam",
                "solution": solver_properties.to_json(),
            },
            follow=False,
        )

    def run_mesh_pipeline(self, context):
        decompN = bpy.context.scene.Compute.CFD.task.decompN
        # snappyHexMeshExt extracts the feature edges from the STL and snaps
        # to them in one run, so no surfaceFeatureExtract step is needed.
        commands = [
            "blockMesh",
            "snappyHexMeshExt -overwrite",
            "!checkMesh -writeSets",
            "foamToSurface -constant surfaceMesh.obj",
        ]
        # A decomposed mesh is written under processor*/ and needs merging.
        if decompN[0] * decompN[1] * decompN[2] > 1:
            commands.insert(2, "!reconstructPar -constant")
        cellset_objects = [obj for obj in bpy.context.visible_objects if obj.Compute.CFD.mesh.makeCellSet]
        if cellset_objects:
            # OpenFOAM 14 replaced setSet with topoSet and reads a
            # system/topoSetDict. MagPy still writes the legacy file.
            logger.warning("Cell sets are not written for OpenFOAM 14 yet. Meshing without them.")

        return self._submit_run(
            context, "Running mesh pipeline", "mesh",
            {
                "task_type": "cfd",
                "cmd": "pipeline",
                "case_dir": "foam",
                "cpus": [int(i) for i in decompN],
                "commands": commands,
            },
            uploads=self.prepare_geometry_items(context),
        )

    def run_solver(self, context):
        """Run foamRun, which reads the solver module from the controlDict.

        OpenFOAM 14 has one solver application: foamRun selects the module
        named by the `solver` entry (incompressibleFluid, fluid, ...) that
        "Write Solver Files" put in system/controlDict.
        """
        control_properties = bpy.context.scene.Compute.CFD.control
        decompN = bpy.context.scene.Compute.CFD.task.decompN
        return self._submit_run(
            context, "Running solver", "solution",
            {
                "task_type": "cfd",
                "cmd": "pipeline",
                "case_dir": "foam",
                "commands": [
                    "foamRun",
                    "reconstructPar -noZero",
                ],
                "cpus": [int(i) for i in decompN],
                "iterations": {"init": control_properties.endTime},
            },
            uploads=self.prepare_geometry_items(context),
        )

    def run_wind_tunnel(self, context):
        mesh_properties = bpy.context.scene.Compute.CFD.mesh
        control_properties = bpy.context.scene.Compute.CFD.control
        decompN = bpy.context.scene.Compute.CFD.task.decompN
        n_angles = control_properties.n_angles
        incr = 360 / n_angles
        mesh_properties_json = mesh_properties.domain_json()
        cell_dimensions = mesh_properties_json["cell_size"]
        bb = mesh_properties_json["bounding_box"]
        bounding_box = [abs(bb["max"][i] - bb["min"][i]) for i in range(3)]

        init_iterations = control_properties.endTime
        run_iterations = control_properties.iters_n or control_properties.endTime
        logger.info(
            f"Wind tunnel: {n_angles} angles, {init_iterations} iterations at the first angle and "
            f"{run_iterations} at the rest. Changing iterations in the task config.json applies "
            f"to the angles that have not started yet."
        )

        config = {
            "cmd": "wind_tunnel",
            "base_dir": ".",
            "cpus": [int(i) for i in decompN],
            "angles": [i * incr for i in range(n_angles)],
            "cell_dimensions": {"x": cell_dimensions, "y": cell_dimensions, "z": cell_dimensions},
            "bounding_box": {"x": bounding_box[0], "y": bounding_box[1], "z": bounding_box[2]},
            "iterations": {
                "init": init_iterations,
                "run": run_iterations,
            },
        }

        # Probe each angle from inside its own case, then the results are
        # collected per angle into results/VWT/postProcessing
        probe = self.probe_config(context, required=False)
        if probe:
            config["probe"] = probe

        uploads = self.prepare_geometry_items(context) + self.prepare_probe_items(context, "foam")
        return self._submit_run(
            context, "Virtual wind tunnel", "VirtualWindTunnel", config, uploads=uploads
        )

    def run_wind_thresholds(self, context):
        """Count the hours over the thresholds of a solved wind tunnel

        The windThresholds application reads the per-angle Utrans fields, so a
        wind tunnel has to be solved in the task case first. With a probe
        object set, only the probed points are written back: the case itself
        stays on the task.
        """
        control_properties = bpy.context.scene.Compute.CFD.control
        postproc_properties = bpy.context.scene.Compute.CFD.postproc

        epw_name = os.path.basename(resolve_epw_path())
        thresholds = self.threshold_config(context)

        config = {
            "cmd": "run_wind_thresholds",
            "base_dir": ".",
            "case_dir": postproc_properties.task_case_dir or "results/VWT",
            "out_dir": control_properties.threshold_out_dir or "results/urbanComfort",
            "epw_file": f"weather/{epw_name}",
            "thresholds": thresholds,
            "north_angle": control_properties.north_angle,
            "patch": control_properties.threshold_patch,
            "offset": control_properties.threshold_offset,
        }

        # Sample the probe object (or the selected objects) when there is one,
        # otherwise the ground patch is sampled and the fields are written into
        # a copy of the mesh.
        probe_sets = self.probe_sets(context, required=False)
        if probe_sets:
            config["sets"] = [
                {"name": probe_set["name"], "file": self.probe_points_path(probe_set["name"], "foam")}
                for probe_set in probe_sets
            ]
            logger.info(f"Wind thresholds at {len(config['sets'])} probe set(s): {[s['name'] for s in config['sets']]}")
        else:
            logger.info(f"Wind thresholds on patch {config['patch']} at {config['offset']} m")

        logger.info(
            f"Wind thresholds {[t['field'] for t in thresholds]} north {config['north_angle']} "
            f"from {config['epw_file']} into {config['out_dir']}"
        )

        uploads = self.prepare_epw_items(context) + self.prepare_probe_items(context, "foam")
        return self._submit_run(
            context, "Wind thresholds", "WindThreshold", config, uploads=uploads
        )

    def local_task_dir(self):
        """This task's folder on this machine, or "" when it is not local

        compute-runner started with --work-dir writes each task into
        <work-dir>/<company>/<task id>, which is the same tree the file API
        serves. Reading the sampled files from it skips the round trip for
        results the runner has just written here.
        """
        postproc_properties = bpy.context.scene.Compute.CFD.postproc
        root = bpy.path.abspath(postproc_properties.local_work_dir or "").strip()
        if not root:
            return ""

        path = resolve_local_task_dir(
            root,
            company_id=bpy.context.scene.Compute.auth.company_id,
            task_id=bpy.context.scene.Compute.CFD.task.task_id,
            case_dir=postproc_properties.task_case_dir,
        )
        if not path:
            logger.warning(f"No local task folder found under {root}. Using the task instead.")
        return path

    def _require_task_id(self):
        task_id = bpy.context.scene.Compute.CFD.task.task_id
        if not task_id:
            raise Exception("No task selected. Use CFD > Task > Get or Create first.")
        return task_id

    # -- cleaning ----------------------------------------------------------

    def _clean_plan(self, context, keep):
        settings = jobs.from_scene(context.scene)
        return cfd_jobs.CleanPlan(
            settings=settings,
            keep=keep,
            base_task_id=settings.task_id,
            base_project_id=settings.project_id,
        )

    def clean_task(self, context):
        if not bpy.context.scene.Compute.CFD.task.task_id:
            logger.info("No task set. Nothing to clean.")
            return None
        kept = ("logs/", "config/")
        keep = lambda path: not path.startswith(kept)
        return cfd_jobs.submit_clean("Cleaning the task", self._clean_plan(context, keep))

    def clean_processor_dirs(self, context):
        keep = lambda path: bool(re.search(r"(^|/)processor[0-9]+/", path))
        return cfd_jobs.submit_clean("Cleaning processor dirs", self._clean_plan(context, keep))

    def clean_mesh_files(self, context, path_prefix="foam"):
        def keep(path):
            return bool(
                re.match(rf"{path_prefix}/constant/polyMesh/", path)
                or path in (f"{path_prefix}/case.foam", f"{path_prefix}/system/blockMeshDict")
            )
        return cfd_jobs.submit_clean("Cleaning mesh files", self._clean_plan(context, keep))

    # -- probes and results ------------------------------------------------

    def probe_sets(self, context, required=True):
        """The objects to probe: the configured probe object, else the selection"""
        postproc_properties = bpy.context.scene.Compute.CFD.postproc
        probe_object = postproc_properties.probe_object
        if probe_object is not None:
            sets = get_sets_from_objects([probe_object])
        else:
            sets = get_sets_from_selected()

        if not sets and required:
            raise Exception("Select the mesh objects to probe, or set a probe object in the post-processing panel")
        return sets

    def probe_points_path(self, name, case_dir):
        """Where the probe points of a set are uploaded in a case"""
        return f"{case_dir.strip('/')}/system/probes/{name}.pts"

    def probe_config(self, context, required=True, fields=None):
        """The probe points and fields, ready to send in a MagPy config"""
        postproc_properties = bpy.context.scene.Compute.CFD.postproc
        fields = fields if fields is not None else postproc_properties.probe_fields
        fields = [i.strip() for i in fields.split(",") if i.strip()]
        sets = self.probe_sets(context, required=required)

        if not sets:
            return None

        logger.info(f"Probing {len(sets)} set(s) for fields: {fields}")
        return {
            "fields": fields,
            "sets": [
                {"name": probe_set["name"], "file": f"system/probes/{probe_set['name']}.pts"}
                for probe_set in sets
            ],
        }

    def _probe_config_builder(self, case_dir, fields, sets):
        """A worker callable that assembles the probe config.

        The sampled times are a gateway listing, so this cannot run in the
        operator; it uses only pure helpers and HTTP.
        """
        def build(task_id):
            times = case_time_names(task_id, case_dir)
            config = {
                "task_type": "cfd",
                "cmd": "pipeline",
                "case_dir": case_dir,
                "cpus": [8, 1, 1],
                "commands": ["write_sample_set", *probe_commands(task_id, case_dir, times)],
                "fields": fields,
                "sets": sets,
            }
            if times:
                config["overrides"] = probe_time_overrides(times)
            return config

        return build

    def _submit_probe(self, context, case_dir, fields, auto_load):
        probe = self.probe_config(context, fields=fields)
        settings = bpy.context.scene.Compute.CFD.task
        if not settings.task_id:
            raise Exception("No task selected. Use CFD > Task > Get or Create first.")
        snapshot = jobs.from_scene(context.scene)
        plan = cfd_jobs.ProbeRunPlan(
            settings=snapshot,
            name="probe",
            build_config=self._probe_config_builder(case_dir, probe["fields"], probe["sets"]),
            uploads=self.prepare_probe_items(context, case_dir),
            follow=bool(auto_load),
            base_task_id=snapshot.task_id,
            base_project_id=snapshot.project_id,
        )
        on_done = None
        if auto_load:
            on_done = lambda task: self._load_probes_after(context, task, case_dir, probe["fields"])
        return cfd_jobs.submit_probe("Probe selected", plan, on_done=on_done)

    def probe_selected(self, context):
        """Probe the selected objects (or the probe object) in the solved case"""
        postproc_properties = bpy.context.scene.Compute.CFD.postproc
        return self._submit_probe(
            context,
            case_dir=postproc_properties.task_case_dir,
            fields=postproc_properties.probe_fields,
            auto_load=bool(postproc_properties.auto_load_probes),
        )

    def probe_vwt(self, context):
        """Probe the wind tunnel angles without loading the results"""
        return self._submit_probe(
            context, case_dir="results/VWT", fields="Utrans,p", auto_load=False
        )

    def _load_probes_after(self, context, task, case_dir, fields):
        if not task or task.get("status") != "COMPLETED":
            return None
        return self.load_probes(context, fields=fields, case_dir=case_dir)

    def rescale_selected(self, context):
        postproc_properties = bpy.context.scene.Compute.CFD.postproc
        (project_id, task_id) = bpy.context.scene.Compute.CFD.task.ids

        attr_name = "probe_result"
        scale = [postproc_properties.probe_min_range, postproc_properties.probe_max_range]

        for obj in bpy.context.selected_objects:
            if not attr_name in obj.data.attributes:
                logger.warn(f"Object {obj.name} has no attribute '{attr_name}' set.  Skipping.")
            # Scale the values
            color_vertices_from_face_attr(obj, scale=scale, attr_name=attr_name)

    def recolor_selected(self, context):
        """Re-apply the chosen colour map to the selected results

        The raw probe values and the range they were scaled with are stored on
        the object, so the colours can be redrawn without loading the files
        again.
        """
        postproc_properties = bpy.context.scene.Compute.CFD.postproc
        attr_name = "probe_result"
        colorscale = postproc_properties.color_scale

        for obj in bpy.context.selected_objects:
            if attr_name not in obj.data.attributes:
                logger.warning(f"Object {obj.name} has no attribute '{attr_name}' set.  Skipping.")
                continue
            scale = [
                obj.get("probe_scale_min", postproc_properties.probe_min_range),
                obj.get("probe_scale_max", postproc_properties.probe_max_range),
            ]
            color_vertices_from_face_attr(
                obj, scale=scale, attr_name=attr_name, colorscale=colorscale
            )

    def local_probe_files(self, local_dir, case_dir, window=None):
        """Relative paths of the sampled .xy files under a local case folder"""
        root = os.path.join(local_dir, case_dir.strip("/").replace("/", os.sep), "postProcessing")
        if not os.path.isdir(root):
            logger.warning(f"No probe results found under {root}. Run a probe first.")
            return []

        found = []
        for folder, _dirs, files in os.walk(root):
            for name in sorted(files):
                if name.endswith(".xy"):
                    path = os.path.join(folder, name)
                    found.append(os.path.relpath(path, local_dir).replace(os.sep, "/"))
        return filter_probe_files(sorted(found), window)

    def _load_plan(self, context, case_dir, list_files, apply, reader, key, label,
                   task_id=None):
        task_id = self._require_task_id() if task_id is None else task_id
        plan = cfd_jobs.LoadPlan(
            settings=jobs.from_scene(context.scene),
            task_id=task_id,
            list_files=list_files,
            apply=apply,
            reader=reader,
            key=key,
        )
        return cfd_jobs.submit_load(label, plan)

    def load_probes(self, context, window=None, fields=None, case_dir=None, scale=None):
        """Download the sampled .xy files and colour the probed objects.

        OpenFOAM writes one file per sample set and time with a column per
        field, at <case>/postProcessing/<function>/<angle>[/<time>]/<set>.xy

        *window* keeps only the files of those times (the hour windows of the
        wind thresholds, or the angles of a wind tunnel) and *fields* keeps
        only those fields, so a large result set can be loaded a part at a time.
        """
        postproc_properties = bpy.context.scene.Compute.CFD.postproc
        case_dir = str(case_dir or postproc_properties.task_case_dir).strip("/")
        local_dir = self.local_task_dir()
        task_id = "" if local_dir else self._require_task_id()
        scale = list(scale or [postproc_properties.probe_min_range, postproc_properties.probe_max_range])
        colorscale = postproc_properties.color_scale

        def list_files():
            if local_dir:
                logger.info(f"Reading probe results from {local_dir}")
                return [
                    TransferItem(path=path)
                    for path in self.local_probe_files(local_dir, case_dir, window=window)
                ]
            logger.info(f"Getting file list for task: {task_id}")
            all_files = list_task_tree(task_id)
            prefix = f"{case_dir}/postProcessing/"
            filenames = [path for path in all_files if path.startswith(prefix) and path.endswith(".xy")]
            filenames = filter_probe_files(filenames, window)
            logger.info(f"Got {len(filenames)} probe files")
            return [TransferItem(path=path) for path in filenames]

        def reader(item):
            if local_dir:
                return local_text(local_dir, item.path)
            return download_text(task_id, item.path)

        def apply(name, payload):
            url = name if local_dir else f"/v1/task/{task_id}/file/{name}"
            handle_probe_data(
                url, payload, scale=scale, fields=fields, colorscale=colorscale
            )

        return self._load_plan(
            context, case_dir, list_files, apply, reader,
            key="probes:%s:%s" % (case_dir, window or ""),
            label="Loading probes",
            task_id=task_id,
        )

    def load_probe_file(self, context, filename="", fields=None, local_dir=None):
        """Read one sampled .xy file and colour the objects from it"""
        postproc_properties = bpy.context.scene.Compute.CFD.postproc
        path = filename.strip("/")
        local_dir = local_dir or (self.local_task_dir() or None)
        task_id = "" if local_dir else self._require_task_id()
        scale = [postproc_properties.probe_min_range, postproc_properties.probe_max_range]
        colorscale = postproc_properties.color_scale

        def reader(item):
            if local_dir:
                return local_text(local_dir, item.path)
            return download_text(task_id, item.path)

        def apply(name, payload):
            url = name if local_dir else f"/v1/task/{task_id}/file/{name}"
            handle_probe_data(name if local_dir else url, payload, scale=scale, fields=fields,
                              colorscale=colorscale)

        return self._load_plan(
            context, "", lambda: [TransferItem(path=path)], apply, reader,
            key="probe_file:%s" % path, label="Loading probe file",
            task_id=task_id,
        )

    def load_thresholds(self, context):
        """Colour the probed objects with the wind threshold results

        The windThresholds application writes one sampled file per hour window:
        window 17 is the whole year and 1-16 are the Lawson seasons and times
        of day. Each threshold holds the fraction of that window's hours above
        the threshold speed, so the colour scale is fixed to 0-1 (0-100%).
        """
        postproc_properties = bpy.context.scene.Compute.CFD.postproc
        logger.info(
            f"Loading wind thresholds from {postproc_properties.threshold_case_dir} "
            f"window {postproc_properties.threshold_window} "
            f"fields {postproc_properties.threshold_fields or 'all'}"
        )
        return self.load_probes(
            context,
            window=postproc_properties.threshold_window,
            fields=postproc_properties.threshold_fields,
            case_dir=postproc_properties.threshold_case_dir,
            scale=[0.0, 1.0],
        )

    def load_field_result_matrix(self, context, filename=""):
        """Load one result matrix file with the same job machinery"""
        postproc_properties = bpy.context.scene.Compute.CFD.postproc
        task_id = self._require_task_id()
        path = filename.strip("/")
        scale = [postproc_properties.probe_min_range, postproc_properties.probe_max_range]
        colorscale = postproc_properties.color_scale

        def apply(name, payload):
            handle_result_matrix_data(
                f"/v1/task/{task_id}/file/{name}", payload,
                scale=scale, colorscale=colorscale,
            )

        return self._load_plan(
            context, "", lambda: [TransferItem(path=path)], apply,
            lambda item: download_text(task_id, item.path),
            key="matrix:%s" % path, label="Loading result matrix",
        )

    def load_field_result_matrices(self, context):
        postproc_properties = bpy.context.scene.Compute.CFD.postproc
        task_id = self._require_task_id()
        case_dir = postproc_properties.matrix_result_case_dir.strip("/")
        scale = [postproc_properties.probe_min_range, postproc_properties.probe_max_range]
        colorscale = postproc_properties.color_scale

        def list_files():
            logger.info(f"Getting file list for task: {task_id}")
            all_files = list_task_tree(task_id)
            prefix = f"{case_dir}/0/"
            fields = [path.split("/")[-1] for path in all_files if path.startswith(prefix)]
            logger.info(f"Got fields: {fields} from files in 0 folder")
            if not fields:
                return []
            pattern = f"{case_dir}/[^/]*\\.({'|'.join(fields)})"
            filenames = [path for path in all_files if re.match(pattern, path)]
            logger.info(f"Getting result matrix: {len(filenames)} file(s)")
            return [TransferItem(path=path) for path in filenames]

        def apply(name, payload):
            handle_result_matrix_data(
                f"/v1/task/{task_id}/file/{name}", payload,
                scale=scale, colorscale=colorscale,
            )

        return self._load_plan(
            context, case_dir, list_files, apply,
            lambda item: download_text(task_id, item.path),
            key="matrix:%s" % case_dir, label="Loading result matrices",
        )


bpy.utils.register_class(SCENE_OT_cfdOperators)

def get_probe_file_names(file_url):
    """Split a probe result path into its case, angle and sample set name.

    The file lives at
    ``<case>/postProcessing/<function>/<angle>[/<time>]/<set>.xy``.
    """
    parts = [part for part in file_url.split("/") if part]
    index = parts.index("postProcessing")
    case_dir = parts[index - 1]
    angle = parts[index + 2]
    set_name = parts[-1].rsplit(".", 1)[0]
    return case_dir, angle, set_name


def get_object_by_set_name(name):
    """Find the Blender object a sample set was created from"""
    for obj in bpy.data.objects:
        if set_name(obj.name) == name:
            return obj
    raise Exception(f"No object found for probe set: {name}")


def get_or_create_collection(parent_collection, name):
    collection = parent_collection.children.get(name)
    if not collection:
        collection = bpy.context.blend_data.collections.new(name=name)
        parent_collection.children.link(collection)
        logger.info(f"Created collection {parent_collection.name} -> {name}")
    return collection


def get_or_create_collection_path(path: list):
    _root = bpy.context.collection
    collections = [_root]
    for i in range(len(path)):
        collections.append(get_or_create_collection(collections[i], path[i]))
    return collections


def add_probe_result_object(case_dir, angle, object_name, field_name, values, points,
                            field_type="vector", scale=[0, 5], colorscale=None):
    """Copy the probed object, and colour the copy with the probed values"""

    target_object_name = f"{angle}-{object_name}-{field_name}"
    logger.info(f"Setting values to collection: {case_dir}/{field_name}/{object_name}-{field_name} in object: {target_object_name} [scale={scale}]")

    # Create the nested collections to where we will store the results for each angle/field
    collections = get_or_create_collection_path([case_dir, field_name, f"{object_name}-{field_name}"])
    target_collection = collections[-1]
    logger.info(f"Got target collection: {'/'.join([i.name for i in collections])}")

    # Delete any object that might already exist
    target_object = target_collection.objects.get(target_object_name)
    if target_object:
        logger.info(f"Deleting existing object {target_object.name} from collection {target_collection.name}")
        bpy.data.objects.remove(target_object, do_unlink=True)

    # Get the object from where these probes originated
    obj = get_object_by_set_name(object_name)

    # Each angle samples a different set of points in a different order, so the
    # point-to-face map has to follow this file's points, not a cached one.
    thread_lock.acquire()
    if not "probe_index" in obj.data.attributes:
        explode_polygons_to_mesh(obj)
    probe_indices = face_probe_index_map(obj, points)
    # Keep an index on the source object for result matrices, whose files carry
    # no coordinates and are mapped by face order
    if not "probe_index" in obj.data.attributes:
        set_face_probe_index_values(obj, probe_indices)
    thread_lock.release()

    # Copy the base object (and mesh) and link to the target collection
    target_object = obj.copy()
    target_object.data = obj.data.copy()
    target_object.name = target_object_name
    target_collection.objects.link(target_object)
    logger.info(f"Copied object {obj.name} to {target_object.name} in collection {target_collection.name}")

    # Set a custom property that tags the object type
    target_object["probe_field_type"] = field_type

    # Ensure that this new object is exploded
    explode_polygons_to_mesh(target_object)

    # Map this file's values onto the faces before colouring
    set_face_probe_index_values(target_object, probe_indices)

    # Color the object
    color_object(target_object, values, points=points, scale=scale, colorscale=colorscale)


def probe_row_value(row, component_indices):
    """One sampled row as a vector, a scalar padded so every value is a Vector"""
    components = [row[index] for index in component_indices]
    return Vector(components) if len(components) > 1 else Vector([components[0], 0, 0])


def probe_field_type(component_indices):
    return "vector" if len(component_indices) > 1 else "scale"


def probe_field_names(fields):
    """The field names to load, from the panel or from a call argument"""
    if isinstance(fields, str) or not fields:
        return [name.strip() for name in str(fields or "").split(",") if name.strip()]
    return list(fields)


def probe_fields_to_load(columns, fields=None):
    """The ``(name, column indices)`` pairs that *fields* asks for"""
    wanted = probe_field_names(fields)
    return [
        (field_name, component_indices)
        for (field_name, component_indices) in probe_fields_from_columns(columns)
        if not wanted or field_name in wanted
    ]


def filter_probe_files(filenames, window=None):
    """Keep the sampled files whose path holds one of the *window* folders

    A wind tunnel writes <case>/postProcessing/<function>/<angle>/..., the wind
    thresholds <case>/postProcessing/<set>/<window>/..., so a window is one of
    the folders between postProcessing and the file.
    """
    wanted = [w.strip() for w in str(window or "").split(",") if w.strip()]
    if not wanted:
        return list(filenames)
    return [path for path in filenames if any(f"/{w}/" in f"/{path}/" for w in wanted)]


def handle_probe_data(file_url, data, scale=[0, 5], fields=None, colorscale=None):
    """Colour the probe objects from one sampled file.

    Every probe point keeps its own sample. Utrans already holds the velocity
    in the model's axes, so the values are passed straight through, whatever
    the angle of the case they were sampled from.
    """
    lines = data.splitlines()
    logger.info(f"GOT DATA FOR {file_url} with {len(lines)} lines.")

    (case_dir, angle, object_name) = get_probe_file_names(file_url)
    angle = "%06.2f" % (float(angle))

    # OpenFOAM samples every field into one file, with a column per component
    columns, rows = parse_probe_file(data)
    if not columns or not rows:
        logger.warning(f"No probe values in {file_url}. Skipping.")
        return None

    points = [row[:3] for row in rows]
    for (field_name, component_indices) in probe_fields_to_load(columns, fields):
        add_probe_result_object(
            case_dir,
            angle,
            object_name,
            field_name,
            [probe_row_value(row, component_indices) for row in rows],
            points,
            field_type=probe_field_type(component_indices),
            scale=scale,
            colorscale=colorscale,
        )

    return None


def get_matrix_result_object_field_names(file_url):
    url_parts = [i for i in file_url.split("/") if i]
    file_name = url_parts[-1]
    field_name = file_name.split(".")[-1]
    object_name = ".".join(file_name.split(".")[:-1])
    case_dir = "-".join([i for i in file_url.split("/file/")[1].split("/") if i][:-1])
    return case_dir, object_name, field_name

def _to(value, _type=float, error_value=None):
    try:
        return _type(value)
    except ValueError:
        return error_value if error_value is not None else value
    return value

def handle_result_matrix_data(file_url, data, scale=[0, 5], colorscale=None):
    from mathutils import Vector
    lines = data.splitlines()
    logger.info(f"GOT DATA FOR {file_url} with {len(lines)} lines.")

    # Deconstruct the file name to get the details of where we will store the object
    (case_dir, object_name, field_name) = get_matrix_result_object_field_names(file_url)

    # Create the nested collections to where we will store the results for each angle/field
    collections = get_or_create_collection_path([case_dir, f"{object_name}-{field_name}"])
    target_collection = collections[-1]
    logger.info(f"Got target collection: {'/'.join([i.name for i in collections])}")

    # Get the data columns
    rows = [row for row in csv.reader(lines, delimiter=",") if row]
    n_columns = len(rows[0])

    for i in range(n_columns):
        values = [Vector([_to(row[i], _type=float, error_value=-1), 0, 0]) for row in rows]

        # Get the 
        target_object_name = f"{object_name}-{field_name}-{'%02i'%(i)}"
        logger.info(f"Setting values to collection: {case_dir}/{field_name}-{object_name} in object: {target_object_name} [scale={scale}]")

        # Delete any object that might already exist
        target_object = target_collection.objects.get(target_object_name)
        if target_object:
            logger.info(f"Deleting existing object {target_object.name} from collection {target_collection.name}")
            bpy.data.objects.remove(target_object, do_unlink=True)

        # Copy the base object (and mesh) and link to the target collection
        obj = bpy.data.objects[object_name]
        target_object = obj.copy()
        target_object.data = obj.data.copy()
        target_object.name = target_object_name
        target_collection.objects.link(target_object)
        logger.info(f"Copied object {obj.name} to {target_object.name} in collection {target_collection.name}")

        # Color the object
        color_object(target_object, values, scale=scale, colorscale=colorscale)

def get_sample_files_set(s):
    name = s.get("name")
    return {"name": name, "file": f"{name}.pts"}


def points_to_bytes(points):
    return json.dumps({"file": points}, indent=4).encode("utf8")


def upload_task_file(task_id, path, payload):
    return put_task_file(task_id, path, payload)
