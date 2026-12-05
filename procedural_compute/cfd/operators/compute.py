###########################################################
# Blender Addon for Procedural Cloud-based Design Tools
# Copyright (C) 2021, Procedural
# License : procedural.build license
# Version : 1.2
# Web     : www.procedural.build
###########################################################


from multiprocessing.sharedctypes import Value
import bpy
import os
import csv
import json
import io
import re
import time

from mathutils import Vector

from procedural_compute.cfd.utils import foamCaseFiles, asciiSTLExport, mesh, foamUtils
from procedural_compute.cfd.utils.foamUtils import formatObjectName
from procedural_compute.core.utils import subprocesses, fileUtils, threads, to_json
from procedural_compute.core.utils.subprocesses import waitSTDOUT
from procedural_compute.core.utils.secrets import secure_login
import procedural_compute.cfd.solvers

from procedural_compute.core.utils.compute.exceptions import DoesNotExist, RequestError
from procedural_compute.core.utils.compute.view import (
    delete_task_file,
    ensure_case_task,
    get_task_file,
    launch_task,
    list_project_tasks,
    list_task_tree,
    put_task_file,
    sync_project_and_task,
    wait_for_task,
)

from .utils import (
    get_sets_from_objects,
    get_sets_from_selected,
    color_object,
    color_vertices_from_face_attr,
    set_face_probe_index,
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


def launch_cfd_task(name, config, upload=None):
    """Start a CFD run and write its MagPy config.json.

    The task is reused across the mesh, solver and control steps so that the
    case directory accumulates the files each step writes.
    """
    settings = bpy.context.scene.Compute.CFD.task
    return launch_task(settings, name, config, task_type="cfd", upload=upload)


class SCENE_OT_cfdOperators(bpy.types.Operator):
    bl_label = "Compute CFD Operations"
    bl_idname = "scene.compute_operators_cfd"
    bl_description = "Compute CFD Operations"

    command: bpy.props.StringProperty(name="Command", description="parse String", default="")

    def execute(self, context):
        if hasattr(self, self.command):
            logger.info(f"\n\n###### EXECUTING CFD OPERATION: {self.command} ######\n")
            getattr(self, self.command)(context)
        else:
            logger.info(f"{self.command}: Attribute not found!")
        return{'FINISHED'}

    def invoke(self, context, event):
        self.execute(context)
        return{'FINISHED'}

    def login(self, context):
        """ Login user with provided details OR credentials from environment variables
        """
        secure_login()

    def refresh(self, context):
        """ """
        bpy.ops.scene.compute_operators_core(command="refresh")

    def get_or_create_project_and_task(self, context):
        _settings = bpy.context.scene.Compute.CFD.task
        return sync_project_and_task(_settings)

    def open_in_browser(self, context):
        auth = bpy.context.scene.Compute.auth
        _settings = bpy.context.scene.Compute.CFD.task
        host = auth.host.rstrip("/")
        task_id = _settings.task_id
        url = f"{host}/v1/task/{task_id}" if task_id else f"{host}/v1/project"
        bpy.ops.wm.url_open(url=url)

    def upload_case_and_probes(self, context):
        """Upload the geometry and the probe points before a run"""
        self.upload_geometry(context)
        self.upload_probe_points(context, "foam")

    def upload_geometry(self, context):
        settings = bpy.context.scene.Compute.CFD.task
        if not settings.task_id:
            ensure_case_task(settings)
        task_id = settings.task_id

        geometry_objects = [obj for obj in bpy.context.visible_objects if not self._separate_stl(obj)]
        geometry = io.StringIO()
        asciiSTLExport.writeObjectsToFile(geometry, objects=geometry_objects)
        geometry.seek(0)
        logger.info("Cast geometry to STL format")

        response = put_task_file(
            task_id,
            "foam/constant/triSurface/cfdGeom.stl",
            geometry.read().encode("utf8"),
        )

        self.upload_separate_surfaces(context)

        return response

    def _separate_stl(self, obj):
        return obj.Compute.CFD.mesh.makeRefinementRegion or obj.Compute.CFD.mesh.makeCellSet

    def _has_cellsets(self):
        cellset_objects = [obj for obj in bpy.context.visible_objects if obj.Compute.CFD.mesh.makeCellSet]
        return True if cellset_objects else False

    def upload_separate_surfaces(self, context):
        (project_id, task_id) = bpy.context.scene.Compute.CFD.task.ids

        logger.info("Writing refinement regions")
        separate_objects = [obj for obj in bpy.context.visible_objects if self._separate_stl(obj)]
        for obj in separate_objects:
            name = foamUtils.formatObjectName(obj.name)
            logger.info(f" - Writing separate stl region: {name}")
            geometry = io.StringIO()
            asciiSTLExport.writeObjectsToFile(geometry, objects = [obj])
            geometry.seek(0)
            logger.info(" -- Cast refinement regions and cell sets to STL format")
            response = put_task_file(
                task_id,
                f"foam/constant/triSurface/{name}.stl",
                geometry.read().encode("utf8"),
            )

    def upload_setset(self, context):
        (project_id, task_id) = bpy.context.scene.Compute.CFD.task.ids

        cellset_objects = [obj for obj in bpy.context.visible_objects if obj.Compute.CFD.mesh.makeCellSet]
        if not cellset_objects:
            return None

        setset_str = ""
        for obj in cellset_objects:
            name = foamUtils.formatObjectName(obj.name)
            setset_str += f'cellSet {name} new surfaceToCell "constant/triSurface/{name}.stl" ((0 0 0)) true true false 0 0\n'

            logger.info(f" - Writing separate setSet file:\n\n {setset_str}")
            response = put_task_file(
                task_id,
                "foam/cellSets.setSet",
                setset_str.encode("utf8"),
            )

    def write_mesh_files(self, context):
        """Upload geometry, then run the mesh dictionary writer on the case."""
        mesh_properties = bpy.context.scene.Compute.CFD.mesh
        return launch_cfd_task("setup mesh", {
            "cmd": "write_mesh",
            "case_dir": "foam",
            "base_mesh": mesh_properties.domain_json(),
            "snappyhex_mesh": mesh_properties.snappy_json(),
        }, upload=lambda: self.upload_geometry(context))

    def write_solver_files(self, context):
        solver_properties = bpy.context.scene.Compute.CFD.solver
        return launch_cfd_task("setup solution", {
            "cmd": "write_solution",
            "case_dir": "foam",
            "solution": solver_properties.to_json(),
        })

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

        return launch_cfd_task("mesh", {
            "task_type": "cfd",
            "cmd": "pipeline",
            "case_dir": "foam",
            "cpus": [int(i) for i in decompN],
            "commands": commands,
        }, upload=lambda: self.upload_geometry(context))

    def run_solver(self, context):
        """Run foamRun, which reads the solver module from the controlDict.

        OpenFOAM 14 has one solver application: foamRun selects the module
        named by the `solver` entry (incompressibleFluid, fluid, ...) that
        "Write Solver Files" put in system/controlDict.
        """
        control_properties = bpy.context.scene.Compute.CFD.control
        decompN = bpy.context.scene.Compute.CFD.task.decompN
        return launch_cfd_task("solution", {
            "task_type": "cfd",
            "cmd": "pipeline",
            "case_dir": "foam",
            "commands": [
                "foamRun",
                "reconstructPar -noZero",
            ],
            "cpus": [int(i) for i in decompN],
            "iterations": {"init": control_properties.endTime},
        }, upload=lambda: self.upload_geometry(context))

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

        return launch_cfd_task("VirtualWindTunnel", config, upload=lambda: self.upload_case_and_probes(context))

    def probe_vwt(self, context):
        postproc_properties = bpy.context.scene.Compute.CFD.postproc
        (project_id, task_id) = bpy.context.scene.Compute.CFD.task.ids

        attrs = {
            "auto_load_probes": False,
            "probe_fields": "Utrans,p",
            "task_case_dir": "results/VWT"
        }

        # Backup original values and set them with above values
        org_attrs = {key: getattr(postproc_properties, key) for key in attrs.keys()}
        [setattr(postproc_properties, key, value) for key, value in attrs.items()]

        self.probe_selected(context)

        # Set the original values again
        [setattr(postproc_properties, key, value) for key, value in org_attrs.items()]

    def upload_epw(self, context=None):
        control_properties = bpy.context.scene.Compute.CFD.control
        task_id = bpy.context.scene.Compute.CFD.task.task_id

        epw_file = bpy.path.abspath(control_properties.epw_file)
        epwName = os.path.basename(epw_file)
        weather_file_path = f"weather/{epwName}"

        with open(epw_file, "rb") as handle:
            logger.info(f"Uploading file {epw_file}")
            put_task_file(task_id, weather_file_path, handle.read())

        return weather_file_path

    def run_wind_thresholds(self, context):
        control_properties = bpy.context.scene.Compute.CFD.control
        epw_name = os.path.basename(bpy.path.abspath(control_properties.epw_file))
        task = launch_cfd_task("WindThreshold", {
            "cmd": "run_wind_thresholds",
            "base_dir": ".",
            "case_dir": "VWT",
            "epw_file": f"weather/{epw_name}",
            "north_angle": control_properties.north_angle,
            "patches": [obj.name for obj in bpy.context.selected_objects if obj.type == "MESH"],
            "set_foam_patch_fields": False,
            "cpus": [control_properties.threshold_cpus, 1, 1],
        }, upload=lambda: self.upload_epw(context))
        return task

    def _task_files(self):
        task_id = bpy.context.scene.Compute.CFD.task.task_id
        if not task_id:
            return [], ""
        return list_task_tree(task_id), task_id

    def _delete_files(self, task_id, paths):
        for path in sorted(paths, reverse=True):
            delete_task_file(task_id, path)
            logger.info(f"Deleted task file: {path}")
            time.sleep(0.02)

    def clean_processor_dirs(self, context):
        files, task_id = self._task_files()
        processor_paths = [path for path in files if re.search(r"(^|/)processor[0-9]+/", path)]
        logger.info(f"Got {len(processor_paths)} processor files")
        self._delete_files(task_id, processor_paths)

    def clean_mesh_files(self, context, path_prefix="foam"):
        files, task_id = self._task_files()
        mesh_files = [
            path for path in files
            if re.match(rf"{path_prefix}/constant/polyMesh/", path)
            or path in (f"{path_prefix}/case.foam", f"{path_prefix}/system/blockMeshDict")
        ]
        logger.info(f"Got {len(mesh_files)} mesh files")
        self._delete_files(task_id, mesh_files)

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

    def upload_probe_points(self, context, case_dir="foam"):
        """Upload the probe points as a file the case can read

        The wind tunnel reads them from foam/, which it copies into the
        template of every angle case.
        """
        task_id = bpy.context.scene.Compute.CFD.task.task_id
        response = None

        for probe_set in self.probe_sets(context, required=False):
            name = probe_set.get("name")
            path = self.probe_points_path(name, case_dir)
            logger.info(f"Uploading {len(probe_set['points'])} probe points for {name} to {path}")
            response = put_task_file(task_id, path, points_to_bytes(probe_set["points"]))

        return response

    def probe_config(self, context, required=True):
        """The probe points and fields, ready to send in a MagPy config"""
        postproc_properties = bpy.context.scene.Compute.CFD.postproc
        fields = [i.strip() for i in postproc_properties.probe_fields.split(",") if i.strip()]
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

    def probe_selected(self, context, dependent_on=None):
        """Probe the selected objects (or the probe object) in the solved case"""
        postproc_properties = bpy.context.scene.Compute.CFD.postproc

        probe = self.probe_config(context)
        task = launch_cfd_task("probe", {
            "task_type": "cfd",
            "cmd": "pipeline",
            "case_dir": postproc_properties.task_case_dir,
            "cpus": [8, 1, 1],
            "commands": [
                "write_sample_set",
                "!foamPostProcess -latestTime",
            ],
            "fields": probe["fields"],
            "sets": probe["sets"],
        }, upload=lambda: self.upload_probe_points(context, postproc_properties.task_case_dir))

        if postproc_properties.auto_load_probes:
            wait_for_task(task)
            self.load_probes(context)

        return task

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

    def load_probe_file(self, context, filename=""):
        """Download one sampled .xy file and colour the objects from it"""
        postproc_properties = bpy.context.scene.Compute.CFD.postproc
        (project_id, task_id) = bpy.context.scene.Compute.CFD.task.ids

        path = filename.strip("/")
        logger.info(f"Downloading probe results: {path}")

        response = get_task_file(task_id, path)
        data = getattr(response, "read_content", None)
        if data is None:
            logger.warning(f"No data returned for {path}")
            return None

        handle_probe_data(
            f"/v1/task/{task_id}/file/{path}",
            data,
            scale=[postproc_properties.probe_min_range, postproc_properties.probe_max_range],
        )
        return None

    def load_probes(self, context):
        """Download the sampled .xy files and colour the probed objects.

        OpenFOAM writes one file per sample set and time with a column per
        field, at <case>/postProcessing/<function>/<angle>[/<time>]/<set>.xy
        """
        postproc_properties = bpy.context.scene.Compute.CFD.postproc
        (project_id, task_id) = bpy.context.scene.Compute.CFD.task.ids

        logger.info(f"Getting file list for task: {task_id}")
        all_files = list_task_tree(task_id)

        prefix = f"{postproc_properties.task_case_dir}/postProcessing/"
        filenames = [path for path in all_files if path.startswith(prefix) and path.endswith(".xy")]
        #filenames = filenames[:1] # for debugging only

        if not filenames:
            logger.warning(f"No probe results found under {prefix}. Run a probe first.")
            return None

        logger.info(f"Got {len(filenames)} probe files: {filenames}")

        for filename in filenames:
            self.load_probe_file(context, filename=filename)

        return None

    def load_field_result_matrix(self, context, filename=""):
        from procedural_compute.core.operators import fetch_async, fetch_sync, test_async

        postproc_properties = bpy.context.scene.Compute.CFD.postproc
        (project_id, task_id) = bpy.context.scene.Compute.CFD.task.ids

        file_url = f"/v1/task/{task_id}/file/{filename.strip('/')}"

        logger.info(f"Requests async download of file from: {file_url}")
        fetch_async(
            file_url,
            callback=handle_result_matrix_data,
            callback_kwargs={"scale": [postproc_properties.probe_min_range, postproc_properties.probe_max_range]},
            timeout=600,
        )
        #test_async(url=file_url, callback=handle_probe_data)

    def load_field_result_matrices(self, context):
        postproc_properties = bpy.context.scene.Compute.CFD.postproc
        (project_id, task_id) = bpy.context.scene.Compute.CFD.task.ids

        # We should first check the VWT folder and get all of the angles that are available
        logger.info(f"Getting file list for task: {task_id}")
        all_files = list_task_tree(task_id)

        # Look at the 0 folder to get the fields
        prefix = f"{postproc_properties.matrix_result_case_dir}/0/"
        field_filenames = {path for path in all_files if path.startswith(prefix)}
        fields = [i.split("/")[-1] for i in field_filenames]
        logger.info(f"Got fields: {fields} from files in 0 folder: {field_filenames}")

        # Filter just the files we want
        _regex = f"{postproc_properties.matrix_result_case_dir}/[^/]*\\.({'|'.join(fields)})"
        filenames = [path for path in all_files if re.match(_regex, path)]
        #filenames = filenames[:1] # for debugging only
        logger.info(f"Getting result matrix: {filenames}")

        for filename in filenames:
            self.load_field_result_matrix(context, filename=filename)

    def clean_task(self, context):
        settings = bpy.context.scene.Compute.CFD.task
        project_id = settings.project_id
        task_id = settings.task_id
        if not task_id:
            logger.info("No task set. Nothing to clean.")
            return None
        try:
            files = list_task_tree(task_id)
        except DoesNotExist:
            files = None
        except RequestError as exc:
            if exc.status_code != 404:
                raise
            files = None
        if files is None:
            logger.info(f"Task {task_id} does not exist. Clearing the stored task id.")
            settings.task_id = ""
            settings.task_data = ""
            return None
        kept = ("logs/", "config/")
        case_files = [path for path in files if not path.startswith(kept)]
        logger.info(f"Deleting {len(case_files)} files on task {task_id}")
        to_json(case_files, log=True)
        self._delete_files(task_id, case_files)
        tasks = list_project_tasks(project_id) if project_id else []
        logger.info(f"Project {project_id} has {len(tasks)} tasks. Leaving them in place.")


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


def get_object_by_set_name(set_name):
    """Find the Blender object a sample set was created from"""
    for obj in bpy.data.objects:
        if formatObjectName(obj.name) == set_name:
            return obj
    raise Exception(f"No object found for probe set: {set_name}")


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


def add_probe_result_object(case_dir, angle, object_name, field_name, values, points, field_type="vector", scale=[0, 5]):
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

    # Set the index of the points against the original object (used later to map result-matrices that don't have coordinates)
    thread_lock.acquire()
    if not "probe_index" in obj.data.attributes:
        explode_polygons_to_mesh(obj)
        set_face_probe_index(obj, points)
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

    # Color the object
    color_object(target_object, values, points=points, scale=scale)


def handle_probe_data(file_url, data, scale=[0, 5]):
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

    for (field_name, component_indices) in probe_fields_from_columns(columns):
        values = []
        for row in rows:
            components = [row[index] for index in component_indices]
            values.append(Vector(components) if len(components) > 1 else Vector([components[0], 0, 0]))

        field_type = "vector" if len(component_indices) > 1 else "scale"
        add_probe_result_object(
            case_dir, angle, object_name, field_name, values, points, field_type=field_type, scale=scale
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

def handle_result_matrix_data(file_url, data, scale=[0, 5]):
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
        color_object(target_object, values, scale=scale)

def get_sample_files_set(s):
    name = s.get("name")
    return {"name": name, "file": f"{name}.pts"}


def points_to_bytes(points):
    return json.dumps({"file": points}, indent=4).encode("utf8")


def upload_task_file(task_id, path, payload):
    return put_task_file(task_id, path, payload)
