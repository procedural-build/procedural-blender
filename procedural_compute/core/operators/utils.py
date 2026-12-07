import random

import bpy

from procedural_compute.core.utils.colorscales import DEFAULT_COLOR_SCALE, sample

import logging
logger = logging.getLogger(__name__)

PROBE_MATERIAL_NAME = "ComputeProbeResults"
COLOR_LAYER_NAME = "Col"


def _get_color_or_random(index, colors):
    if index < len(colors):
        return colors[index]
    return [random.random() for i in range(3)]


def _get_value_or_random(index, values):
    if index < len(values):
        return values[index]
    return random.random()


def _get_or_create_color_layer(mesh):
    return mesh.vertex_colors.get("Col") or mesh.vertex_colors.new()


def is_exploded(obj):
    mesh = obj.data
    n_vertices_expected = sum([p.loop_total for p in mesh.polygons])
    return n_vertices_expected == len(mesh.vertices)


def explode_polygons_to_mesh(obj, force=False):
    """ Explode all of the polygons to separate polygons without any linking
    vertices.  This is required for coloring the faces with vertex colors.
    """
    if (not force) and is_exploded(obj):
        logger.info(f"Mesh on object {obj.name} is already exploded.  Not exploding faces.  Set kwarg force=True to bypass this.")
        return None

    logger.info(f"Exploding faces on mesh for object: {obj.name}")
    vertices = []
    faces = []
    # Construct a new set of vertices and faces
    for poly in obj.data.polygons:
        face_start_index = len(vertices)
        # Add the vertices to the global list
        for vi in poly.vertices:
            vertices.append(obj.data.vertices[vi].co.to_tuple())
        # The face is just a straight range of these vertices
        faces.append([vi + face_start_index for vi in range(len(poly.vertices))])
    # Remove the original mesh
    obj.data.clear_geometry()
    # Add in the new vertices and faces
    obj.data.from_pydata(vertices, [], faces)


def ensure_probe_material(obj, color_layer=COLOR_LAYER_NAME):
    """Give *obj* an unlit material that shows its colour layer

    The Solid viewport draws the colour layer directly, but Material Preview
    and Rendered only see materials, so the same colours are wired through an
    emission shader to keep a flat, comparable look.
    """
    material = bpy.data.materials.get(PROBE_MATERIAL_NAME)
    if material is None:
        material = bpy.data.materials.new(PROBE_MATERIAL_NAME)
        material.use_nodes = True
        nodes = material.node_tree.nodes
        nodes.clear()

        output = nodes.new('ShaderNodeOutputMaterial')
        output.location = (300, 0)
        emission = nodes.new('ShaderNodeEmission')
        emission.location = (0, 0)
        attribute = nodes.new('ShaderNodeVertexColor')
        attribute.layer_name = color_layer
        attribute.location = (-250, 0)

        material.node_tree.links.new(attribute.outputs['Color'], emission.inputs['Color'])
        material.node_tree.links.new(emission.outputs['Emission'], output.inputs['Surface'])
        material.diffuse_color = (0.8, 0.8, 0.8, 1.0)

    if material.name not in [item.name for item in obj.data.materials if item]:
        obj.data.materials.append(material)
    return material


def color_polygons(obj, values=[], alpha=1.0, try_explode=True, force_explode=False,
                   colorscale=DEFAULT_COLOR_SCALE, material=True):
    """Color the polygons of an object from values in 0..1 on a colour map"""
    mesh = obj.data

    # Check the number of faces match the number of values provided
    n_faces = len(mesh.polygons)
    if not len(values) == n_faces:
        raise ValueError("len(values) is not equal to number of faces")

    # Ensure the object is exploded into separate polygons (no common vertices)
    if try_explode:
        explode_polygons_to_mesh(obj, force=force_explode)

    # Create the color layer if it doesn't exist
    color_layer = _get_or_create_color_layer(mesh)
    # Color the polygons
    for polygon in mesh.polygons:
        red, green, blue = sample(colorscale, values[polygon.index])
        # Set the color for the vertices from the face color
        for vi in polygon.vertices:
            color_layer.data[vi].color = (red, green, blue, alpha)

    if material:
        ensure_probe_material(obj)


def print_poly_colors(obj):
    color_layer = obj.data.vertex_colors["Col"]
    for poly in obj.data.polygons:
        vertex_indices = [i for i in poly.vertices]
        logger.info(f"POLYGON: {poly.index}: {vertex_indices}")
        for vi in poly.vertices:
            color_values = [i for i in color_layer.data[vi].color]
            logger.info(f" - {vi}: {color_values}")
