from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.workflows import _design_plan, _shade_mppt


class ExceptionNarrowingDiagnosticsTests(unittest.TestCase):
    def _workspace_with_variant(self) -> tuple[tempfile.TemporaryDirectory, Path]:
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        (root / "Projects").mkdir()
        (root / "Projects" / "demo.VC0").write_text("dummy", encoding="utf-8")
        return tmp, root

    def test_layout_preview_value_error_logs_and_falls_back(self) -> None:
        tmp, root = self._workspace_with_variant()
        self.addCleanup(tmp.cleanup)
        with patch("pvsyst_auto.workflows.report_layout.extract_vc_layout_preview", side_effect=ValueError("bad layout")):
            with self.assertLogs("pvsyst_auto.workflows._shade_mppt", level="WARNING") as logs:
                result = _shade_mppt.extract_variant_3d_obstacles(root, "demo.PRJ", "VC0")
        self.assertEqual(result, [])
        self.assertTrue(any("simplified block parser" in line for line in logs.output))

    def test_layout_preview_unexpected_error_propagates(self) -> None:
        tmp, root = self._workspace_with_variant()
        self.addCleanup(tmp.cleanup)
        with patch("pvsyst_auto.workflows.report_layout.extract_vc_layout_preview", side_effect=RuntimeError("bug")):
            with self.assertRaises(RuntimeError):
                _shade_mppt.extract_variant_3d_obstacles(root, "demo.PRJ", "VC0")

    def test_obstacle_profile_value_error_logs_and_falls_back(self) -> None:
        obs = {"kind": "building", "name": "B", "x": 0.0, "y": 0.0, "z": 0.0}
        with patch("pvsyst_auto.scene.author.obstacle_profiles", side_effect=ValueError("bad obstacle")):
            with self.assertLogs("pvsyst_auto.workflows._shade_mppt", level="WARNING") as logs:
                result = _shade_mppt._obstacle_dict_to_tris(obs)
        self.assertTrue(result)
        self.assertTrue(any("generic mesh/box conversion" in line for line in logs.output))

    def test_obstacle_profile_unexpected_error_propagates(self) -> None:
        obs = {"kind": "building", "name": "B"}
        with patch("pvsyst_auto.scene.author.obstacle_profiles", side_effect=RuntimeError("bug")):
            with self.assertRaises(RuntimeError):
                _shade_mppt._obstacle_dict_to_tris(obs)

    def test_component_resolution_value_error_logs_and_falls_back(self) -> None:
        store = type("Store", (), {"components": object()})()
        resolved = {"PAN": {"name": "m.PAN"}, "OND": {"name": "i.OND"}}
        with patch("pvsyst_auto.engineering.sizing._resolve_loose_component", side_effect=ValueError("missing")),              patch.object(_design_plan, "discover_design_inputs", return_value={"resolved_components": resolved}):
            with self.assertLogs("pvsyst_auto.workflows._design_plan", level="WARNING") as logs:
                result = _design_plan._resolve_pan_ond_fast(
                    store, {"file_name": "m.PAN"}, {"file_name": "i.OND"}
                )
        self.assertEqual(result, (resolved["PAN"], resolved["OND"]))
        self.assertTrue(any("workspace component discovery" in line for line in logs.output))

    def test_component_resolution_unexpected_error_propagates(self) -> None:
        store = type("Store", (), {"components": object()})()
        with patch("pvsyst_auto.engineering.sizing._resolve_loose_component", side_effect=RuntimeError("bug")):
            with self.assertRaises(RuntimeError):
                _design_plan._resolve_pan_ond_fast(
                    store, {"file_name": "m.PAN"}, {"file_name": "i.OND"}
                )


if __name__ == "__main__":
    unittest.main()
