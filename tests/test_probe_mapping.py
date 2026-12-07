"""Every sampled file maps its own points onto the faces of the probe plane."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bpy
from mathutils import Vector

import procedural_compute.core  # noqa: F401  (initialises core before the cfd package)
from procedural_compute.cfd.operators.compute import add_probe_result_object

# A 3x3 grid of vertices makes four quads, each centred on one probe point
_GRID = [
    (0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (2.0, 0.0, 0.0),
    (0.0, 1.0, 0.0), (1.0, 1.0, 0.0), (2.0, 1.0, 0.0),
    (0.0, 2.0, 0.0), (1.0, 2.0, 0.0), (2.0, 2.0, 0.0),
]
_QUADS = [[0, 1, 4, 3], [1, 2, 5, 4], [3, 4, 7, 6], [4, 5, 8, 7]]
_CENTERS = [(0.5, 0.5, 0.0), (1.5, 0.5, 0.0), (0.5, 1.5, 0.0), (1.5, 1.5, 0.0)]


def _probe_plane(name="probe_plane"):
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(_GRID, [], _QUADS)
    obj = bpy.data.objects.new(name, mesh)
    bpy.context.scene.collection.objects.link(obj)
    return obj


def _face_values(obj):
    """The x component stored on each face, keyed by the face's centre"""
    stored = [0.0] * (len(obj.data.polygons) * 3)
    obj.data.attributes["probe_result"].data.foreach_get("vector", stored)
    values = {}
    for index, polygon in enumerate(obj.data.polygons):
        centre = tuple(round(value, 2) for value in polygon.center)
        values[centre] = round(stored[index * 3], 3)
    return values


class PerFileProbeMappingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.plane = _probe_plane()

    def tearDown(self) -> None:
        for name in (
            "000.00-probe_plane-Utrans",
            "180.00-probe_plane-Utrans",
        ):
            obj = bpy.data.objects.get(name)
            if obj:
                bpy.data.objects.remove(obj, do_unlink=True)
        bpy.data.objects.remove(self.plane, do_unlink=True)
        for name in ("probe_plane-Utrans", "Utrans", "TestCase"):
            collection = bpy.data.collections.get(name)
            if collection:
                bpy.data.collections.remove(collection)

    def _load(self, angle, points, values):
        add_probe_result_object(
            "TestCase",
            angle,
            "probe_plane",
            "Utrans",
            [Vector([value, 0.0, 0.0]) for value in values],
            [list(point) for point in points],
            field_type="vector",
            scale=[0.0, 100.0],
            colorscale="Cool to Warm",
        )

    def test_reversed_points_keep_their_own_faces(self) -> None:
        """A second file with another point order must not reuse the first map"""
        self._load("000.00", _CENTERS, [1.0, 2.0, 3.0, 4.0])
        self._load("180.00", list(reversed(_CENTERS)), [10.0, 20.0, 30.0, 40.0])

        first = _face_values(bpy.data.objects["000.00-probe_plane-Utrans"])
        second = _face_values(bpy.data.objects["180.00-probe_plane-Utrans"])

        self.assertEqual(first[(0.5, 0.5, 0.0)], 1.0)
        self.assertEqual(first[(1.5, 1.5, 0.0)], 4.0)
        self.assertEqual(second[(0.5, 0.5, 0.0)], 40.0)
        self.assertEqual(second[(1.5, 1.5, 0.0)], 10.0)

    def test_a_subset_of_points_leaves_the_other_faces_empty(self) -> None:
        self._load("000.00", _CENTERS[:2], [1.0, 2.0])

        values = _face_values(bpy.data.objects["000.00-probe_plane-Utrans"])
        self.assertEqual(values[(0.5, 0.5, 0.0)], 1.0)
        self.assertEqual(values[(1.5, 0.5, 0.0)], 2.0)
        self.assertEqual(values[(0.5, 1.5, 0.0)], 0.0)
        self.assertEqual(values[(1.5, 1.5, 0.0)], 0.0)

    def test_the_source_object_keeps_an_index_for_matrix_results(self) -> None:
        self._load("000.00", _CENTERS, [1.0, 2.0, 3.0, 4.0])
        self.assertIn("probe_index", self.plane.data.attributes)


if __name__ == "__main__":
    unittest.main(argv=["test_probe_mapping"])
