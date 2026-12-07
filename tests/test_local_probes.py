"""Reading probe results from a compute-runner work directory."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import procedural_compute.core  # noqa: F401  (initialises core before the cfd package)
from procedural_compute.cfd.operators import compute


class LocalTaskDirTests(unittest.TestCase):
    def test_a_task_folder_can_be_selected_directly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            task = Path(tmp) / "3" / "task-1"
            (task / "results" / "VWT").mkdir(parents=True)
            self.assertEqual(
                compute.resolve_local_task_dir(str(task), "3", "task-1", "results/VWT"),
                str(task),
            )

    def test_a_company_folder_resolves_to_the_task(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            company = Path(tmp) / "3"
            task = company / "task-1"
            (task / "results" / "VWT").mkdir(parents=True)
            self.assertEqual(
                compute.resolve_local_task_dir(str(company), "3", "task-1", "results/VWT"),
                str(task),
            )

    def test_a_work_dir_resolves_through_the_company(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            task = Path(tmp) / "3" / "task-1"
            (task / "results" / "VWT").mkdir(parents=True)
            self.assertEqual(
                compute.resolve_local_task_dir(tmp, "3", "task-1", "results/VWT"),
                str(task),
            )

    def test_a_work_dir_finds_the_task_without_a_company(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            task = Path(tmp) / "3" / "task-1"
            (task / "results" / "VWT").mkdir(parents=True)
            self.assertEqual(
                compute.resolve_local_task_dir(tmp, "", "task-1", "results/VWT"),
                str(task),
            )

    def test_a_task_folder_without_an_id_is_recognised_by_its_results(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            task = Path(tmp) / "task-1"
            (task / "results" / "VWT").mkdir(parents=True)
            self.assertEqual(
                compute.resolve_local_task_dir(str(task), "", "", "results/VWT"),
                str(task),
            )

    def test_a_missing_folder_is_not_a_task(self) -> None:
        self.assertEqual(
            compute.resolve_local_task_dir("/does/not/exist", "3", "task-1", "results/VWT"),
            "",
        )


class ProbeCommandTests(unittest.TestCase):
    """Probing a wind tunnel samples every angle, a plain case only its latest time"""

    def test_a_wind_tunnel_samples_each_angle(self) -> None:
        from unittest.mock import patch

        def fake_list(_task_id, path):
            if path.endswith("/system"):
                return [{"file": "vwtDict", "kind": "file"}, {"file": "controlDict", "kind": "file"}]
            return [
                {"file": "constant", "kind": "dir"},
                {"file": "postProcessing", "kind": "dir"},
                {"file": "22.5", "kind": "dir"},
                {"file": "0", "kind": "dir"},
                {"file": "180", "kind": "dir"},
            ]

        with patch.object(compute, "list_task_files", fake_list):
            commands = compute.probe_commands("tid-1", "results/VWT")

        self.assertEqual(
            commands,
            [
                "!foamPostProcess -time 0",
                "!foamPostProcess -time 22.5",
                "!foamPostProcess -time 180",
            ],
        )

    def test_a_plain_case_samples_the_latest_time(self) -> None:
        from unittest.mock import patch

        with patch.object(compute, "list_task_files", return_value=[{"file": "controlDict", "kind": "file"}]):
            commands = compute.probe_commands("tid-1", "results/case")

        self.assertEqual(commands, ["!foamPostProcess -latestTime"])

    def test_no_task_falls_back_to_the_latest_time(self) -> None:
        self.assertEqual(compute.probe_commands("", "results/VWT"), ["!foamPostProcess -latestTime"])

    def test_each_angle_gets_time_bounds(self) -> None:
        """startFrom latestTime would otherwise write only the last angle"""
        self.assertEqual(
            compute.probe_time_overrides(["0", "22.5", "337.5"]),
            {"startTime": 0.0, "endTime": 337.5},
        )

    def test_time_bounds_are_empty_without_times(self) -> None:
        self.assertEqual(compute.probe_time_overrides([]), {})


class EpwPathTests(unittest.TestCase):
    """The weather file is found beside the blend when the panel path is stale"""

    def _patch_control(self, epw: str):
        from unittest.mock import MagicMock, patch

        control = MagicMock()
        control.epw_file = epw
        scene = MagicMock()
        scene.Compute.CFD.control = control
        return patch.object(compute.bpy, "context", MagicMock(scene=scene))

    def test_a_file_next_to_the_blend_is_found(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            epw = Path(tmp) / "site.epw"
            epw.write_text("weather")
            with (
                self._patch_control("weather/site.epw"),
                patch.object(compute.bpy.path, "abspath", lambda _p: str(Path(tmp) / "weather" / "site.epw")),
                patch.object(compute, "blend_directory", lambda: tmp),
            ):
                self.assertEqual(compute.resolve_epw_path(), str(epw))

    def test_a_missing_file_names_the_path(self) -> None:
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmp:
            with (
                self._patch_control("weather/missing.epw"),
                patch.object(compute.bpy.path, "abspath", lambda _p: str(Path(tmp) / "weather" / "missing.epw")),
                patch.object(compute, "blend_directory", lambda: tmp),
            ):
                with self.assertRaises(Exception) as error:
                    compute.resolve_epw_path()

        self.assertIn("missing.epw", str(error.exception))
        self.assertIn("Wind Threshold", str(error.exception))


class LocalProbeFileTests(unittest.TestCase):
    def test_probe_files_are_relative_and_sorted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            task = Path(tmp) / "3" / "task-1"
            samples = task / "results" / "VWT" / "postProcessing" / "probePlane"
            for angle in ("22.5", "0"):
                folder = samples / angle / "50"
                folder.mkdir(parents=True)
                (folder / "probe_plane.xy").write_text("x y z\n")
            (samples / "notes.txt").write_text("ignore me")

            found = compute.SCENE_OT_cfdOperators.local_probe_files(
                None, str(task), "results/VWT"
            )

        self.assertEqual(
            found,
            [
                "results/VWT/postProcessing/probePlane/0/50/probe_plane.xy",
                "results/VWT/postProcessing/probePlane/22.5/50/probe_plane.xy",
            ],
        )

    def test_a_window_keeps_only_those_angles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            task = Path(tmp) / "3" / "task-1"
            samples = task / "results" / "VWT" / "postProcessing" / "probePlane"
            for angle in ("22.5", "0"):
                folder = samples / angle / "50"
                folder.mkdir(parents=True)
                (folder / "probe_plane.xy").write_text("x y z\n")

            found = compute.SCENE_OT_cfdOperators.local_probe_files(
                None, str(task), "results/VWT", window="22.5"
            )

        self.assertEqual(
            found,
            ["results/VWT/postProcessing/probePlane/22.5/50/probe_plane.xy"],
        )


if __name__ == "__main__":
    unittest.main(argv=["test_local_probes"])
