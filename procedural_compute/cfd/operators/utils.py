import bpy
import mathutils
import logging
import re
from mathutils import Vector

from procedural_compute.core.operators.utils import explode_polygons_to_mesh, color_polygons
from procedural_compute.core.utils.colorscales import DEFAULT_COLOR_SCALE

logger = logging.getLogger(__name__)


def object_face_centers(obj):
    return [(obj.matrix_world @ p.center).to_tuple() for p in obj.data.polygons]


def set_name(object_name: str) -> str:
    """Return an OpenFOAM word for a Blender object name.

    Sample sets become a dictionary key and a file name in OpenFOAM, so the
    dots of a duplicated object name ('ProbePlane.000') are not allowed.
    """
    cleaned = re.sub(r"[^A-Za-z0-9_]+", "_", (object_name or "").strip()).strip("_")
    cleaned = cleaned or "set"
    if cleaned[0].isdigit():
        cleaned = "_" + cleaned
    return cleaned


def object_to_set(obj):
    return {
        "name": set_name(obj.name),
        "points": object_face_centers(obj)
    }


def get_sets_from_selected():
    return [object_to_set(obj) for obj in bpy.context.selected_objects if obj.type == "MESH"]


def get_sets_from_objects(objects):
    return [object_to_set(obj) for obj in objects if obj.type == "MESH"]


def probe_fields_from_columns(columns: list):
    """Group the sampled columns into fields.

    OpenFOAM writes one column per vector component ('Utrans_x', 'Utrans_y',
    'Utrans_z') and a single column for a scalar ('p'). Only the x, y and z
    suffices group: a scalar can carry an underscore of its own ('Uav_std').
    """
    fields = []
    index = 3  # The first three columns are the point coordinates
    while index < len(columns):
        name = columns[index]
        if name.endswith(("_x", "_y", "_z")):
            prefix = name.rsplit("_", 1)[0]
            components = []
            while index < len(columns) and columns[index].rsplit("_", 1)[0] == prefix:
                components.append(index)
                index += 1
            fields.append((prefix, components))
        else:
            fields.append((name, [index]))
            index += 1
    return fields


def parse_probe_file(data):
    """Split a sampled .xy file into its column names, points and rows"""

    lines = [line for line in data.splitlines() if line.strip()]
    header = next((line for line in lines if line.startswith("#")), "")
    columns = header.lstrip("#").split()
    rows = [[float(value) for value in line.split()] for line in lines if not line.startswith("#")]
    return columns, rows


def _scale(value, scale=[0, 1]):
    if value < scale[0]:
        return 0
    elif value > scale[1]:
        return 1
    elif scale[1] == scale[0]:
        return 0
    else:
        value = (value - scale[0]) / (scale[1] - scale[0])
    return value


def _value_to_vector(values):
    # Get the raw value (NOTE! even scalars are saved as a vector)
    if not len(values) > 1:
        values = [values[0], 0, 0]
    return Vector(values)


def point_and_value_vectors(line: str):
    parts = [float(i) for i in line.split()]
    return parts[:3], _value_to_vector(parts[3:])


def get_probe_points_and_values(lines):
    point_value_tuples = [point_and_value_vectors(line) for line in lines]
    return list(zip(*point_value_tuples))


def face_probe_index_map(obj, points, warning_tol=1e-3):
    """ Given a list of points map the index to a custom face-attribute on the object mesh"""
    mesh = obj.data
    size = len(mesh.polygons)

    # Populate a kdtree with polygon centers
    kd = mathutils.kdtree.KDTree(size)
    for p in mesh.polygons:
        kd.insert(obj.matrix_world @ p.center, p.index)
    kd.balance()

    probe_indices = [-1 for i in range(size)]
    for i in range(len(points)):
        point = points[i]
        # Get the nearest polygon face to the point
        co, index, dist = kd.find(point)
        if dist > warning_tol:
            logger.info(f"Point {point} not within {warning_tol} of face center.  Got distance {dist} to polygon {index} at {co}")
        # Set the attribute value
        probe_indices[index] = i
    
    return probe_indices


def set_face_probe_index_values(obj, probe_indices, attr_name="probe_index"):
    """Store a point index on each face, -1 meaning the face was not sampled"""
    mesh_attr = _get_or_create_attribute(obj.data, attr_name, type='INT', domain='FACE')
    mesh_attr.data.foreach_set('value', probe_indices)
    logger.info(f"Set face attribute {attr_name} on object {obj.name}")


def set_face_probe_index(obj, points, attr_name="probe_index"):
    set_face_probe_index_values(obj, face_probe_index_map(obj, points), attr_name=attr_name)


def get_face_probe_value(obj, values, default=Vector([0, 0, 0]), attr_name="probe_index"):
    probe_indices = [-1] * len(obj.data.polygons)
    obj.data.attributes[attr_name].data.foreach_get('value', probe_indices)
    return [(values[i] if i >= 0 else default) for i in probe_indices]


def map_to_polygons(obj, points, values, default=Vector([0, 0, 0]), warning_tol=1e-3):
    probe_indices = face_probe_index_map(obj, points)
    return [(values[i] if i >= 0 else default) for i in probe_indices]


def _flatten(vectors: list):
    return [i for v in vectors for i in v]


def _value(vector, field_type="vector"):
    return vector.magnitude if field_type == "vector" else vector[0]


def face_attr_to_scaled_values(obj, scale=[0, 1], attr_name="probe_result"):
    field_type = obj.get("probe_field_type", "vector")
    values = [_value(i.vector, field_type=field_type) for i in obj.data.attributes[attr_name].data]
    return [_scale(i, scale=scale) for i in values]


def resolve_colorscale(colorscale=None, obj=None):
    """The colour map to use: the given one, the object's, or the scene's"""
    if colorscale:
        return colorscale
    if obj is not None:
        stored = obj.get("probe_colorscale")
        if stored:
            return stored
    try:
        return bpy.context.scene.Compute.CFD.postproc.color_scale
    except AttributeError:
        return DEFAULT_COLOR_SCALE


def color_vertices_from_face_attr(obj, alpha=1.0, scale=[0, 1], attr_name="probe_result",
                                  colorscale=None):
    # Color the vertices from raw values set as face attributes
    colorscale = resolve_colorscale(colorscale, obj=obj)
    logger.info(f"Scaling face values from object {obj.name} [scale={scale}, colorscale={colorscale}]")
    scale_values = face_attr_to_scaled_values(obj, scale=scale)

    # Save the scale properties as a custom property on this object
    obj["probe_scale_min"] = scale[0]
    obj["probe_scale_max"] = scale[1]
    obj["probe_colorscale"] = colorscale

    logger.info(f"Setting color of object vertices {obj.name} [alpha={alpha}]")
    color_polygons(obj, values=scale_values, alpha=alpha, colorscale=colorscale)

def _get_or_create_attribute(mesh, attr_name, **kwargs):
    if not attr_name in mesh.attributes:
        return mesh.attributes.new(name=attr_name, **kwargs)
    return mesh.attributes[attr_name]

def _ensure_probe_index_set(obj, attr_name="probe_index", points=[]):
    if attr_name in obj.data.attributes:
        return None
    if not points:
        raise Exception(f"No attribute probe_index found on object: {obj.name} and no points provided to function color_object.  Unable to map results to vertex colors.")
    logger.info(f"Setting probe_index attribute on mesh faces for object: {obj.name}")
    set_face_probe_index(obj, points)

def color_object(obj, values: list[Vector], points=[], scale=[0, 1], alpha=1.0,
                 colorscale=None):
    attr_name = "probe_result"

    # Match the points to the polygon centers (because openfoam crops them out)
    logger.info("Mapping points and values to polygon centers")
    if points:
        # Sample points that fall outside the mesh are dropped per file, so the
        # row order differs between angles and the stored probe_index of an
        # earlier file does not apply. Map this file's points every time.
        face_values = map_to_polygons(obj, points, values)
    else:
        _ensure_probe_index_set(obj, points=points)
        face_values = get_face_probe_value(obj, values)
    logger.info("Done mapping points and values to polygon centers")

    # Get the values in the strings as floats
    logger.info(f"Setting raw probe result data on face attribute: {attr_name} on object: {obj.name}")
    _get_or_create_attribute(
        obj.data, attr_name, type='FLOAT_VECTOR', domain='FACE'
    ).data.foreach_set(
        'vector', _flatten(face_values)
    )
    logger.info(f"Done setting raw probe data to face attributes")

    # Color the vertices from raw values set as face attributes
    color_vertices_from_face_attr(
        obj, alpha=alpha, scale=scale, attr_name=attr_name, colorscale=colorscale
    )
    logger.info(f"Done coloring object")
