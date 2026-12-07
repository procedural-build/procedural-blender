"""Colour maps applied to the probe values."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bpy

from procedural_compute.core.operators.utils import color_polygons, PROBE_MATERIAL_NAME
from procedural_compute.core.utils import colorscales


class ColorScaleTests(unittest.TestCase):
    def test_the_paraview_presets_are_available(self) -> None:
        self.assertEqual(
            colorscales.color_scale_names(),
            [
                "X Ray",
                "Cool to Warm",
                "Rainbow Uniform",
                "Blue to Red Rainbow",
                "Black-Body Radiation",
                "Blue Orange",
                "Inferno",
                "Turbo",
            ],
        )

    def test_the_default_is_the_grey_scale(self) -> None:
        self.assertEqual(colorscales.DEFAULT_COLOR_SCALE, "X Ray")
        self.assertEqual(colorscales.sample("X Ray", 0.0), (0.0, 0.0, 0.0))
        self.assertEqual(colorscales.sample("X Ray", 1.0), (1.0, 1.0, 1.0))
        self.assertAlmostEqual(colorscales.sample("X Ray", 0.5)[0], 0.5)

    def test_cool_to_warm_goes_blue_white_red(self) -> None:
        low = colorscales.sample("Cool to Warm", 0.0)
        middle = colorscales.sample("Cool to Warm", 0.5)
        high = colorscales.sample("Cool to Warm", 1.0)
        self.assertGreater(low[2], low[0])
        self.assertGreater(high[0], high[2])
        self.assertGreater(middle[0], 0.8)
        self.assertGreater(middle[1], 0.8)

    def test_values_are_clamped_to_the_end_colours(self) -> None:
        self.assertEqual(
            colorscales.sample("Rainbow Uniform", -5.0),
            colorscales.sample("Rainbow Uniform", 0.0),
        )
        self.assertEqual(
            colorscales.sample("Rainbow Uniform", 5.0),
            colorscales.sample("Rainbow Uniform", 1.0),
        )

    def test_an_unknown_name_falls_back_to_the_default(self) -> None:
        self.assertEqual(
            colorscales.sample("Not a preset", 0.25),
            colorscales.sample(colorscales.DEFAULT_COLOR_SCALE, 0.25),
        )

    def test_every_preset_samples_valid_colours(self) -> None:
        for name in colorscales.color_scale_names():
            positions = [position for position, _color in colorscales.COLOR_SCALES[name]]
            self.assertEqual(positions[0], 0.0, name)
            self.assertEqual(positions[-1], 1.0, name)
            self.assertEqual(positions, sorted(positions), name)
            for step in range(11):
                red, green, blue = colorscales.sample(name, step / 10)
                for channel in (red, green, blue):
                    self.assertGreaterEqual(channel, 0.0, name)
                    self.assertLessEqual(channel, 1.0, name)

    def test_apply_maps_every_value(self) -> None:
        colours = colorscales.apply("Turbo", [0.0, 0.5, 1.0])
        self.assertEqual(len(colours), 3)
        self.assertNotEqual(colours[0], colours[2])


class ColoredPolygonsTests(unittest.TestCase):
    def _two_face_mesh(self, name: str):
        mesh = bpy.data.meshes.new(name)
        mesh.from_pydata(
            [(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0), (2, 0, 0), (2, 1, 0)],
            [],
            [[0, 1, 2, 3], [1, 4, 5, 2]],
        )
        obj = bpy.data.objects.new(name, mesh)
        bpy.context.scene.collection.objects.link(obj)
        return obj

    def test_a_colour_scale_is_applied_instead_of_grey(self) -> None:
        obj = self._two_face_mesh("colorscale-coolwarm")
        color_polygons(obj, values=[0.0, 1.0], colorscale="Cool to Warm", material=False)

        colors = [tuple(round(channel, 2) for channel in item.color) for item in obj.data.vertex_colors["Col"].data]
        self.assertTrue(any(abs(red - green) > 0.1 or abs(green - blue) > 0.1 for red, green, blue, _alpha in colors))

        bpy.data.objects.remove(obj, do_unlink=True)

    def test_the_default_stays_greyscale(self) -> None:
        obj = self._two_face_mesh("colorscale-grey")
        color_polygons(obj, values=[0.0, 1.0], material=False)

        for item in obj.data.vertex_colors["Col"].data:
            red, green, blue, _alpha = item.color
            self.assertAlmostEqual(red, green, places=2)
            self.assertAlmostEqual(green, blue, places=2)

        bpy.data.objects.remove(obj, do_unlink=True)

    def test_the_result_material_shows_the_colour_layer(self) -> None:
        obj = self._two_face_mesh("colorscale-material")
        color_polygons(obj, values=[0.0, 1.0], colorscale="Turbo")

        self.assertIn(PROBE_MATERIAL_NAME, [item.name for item in obj.data.materials if item])
        material = bpy.data.materials[PROBE_MATERIAL_NAME]
        attribute = next(node for node in material.node_tree.nodes if node.bl_idname == "ShaderNodeVertexColor")
        self.assertEqual(attribute.layer_name, "Col")

        bpy.data.objects.remove(obj, do_unlink=True)


if __name__ == "__main__":
    unittest.main(argv=["test_colorscales"])
