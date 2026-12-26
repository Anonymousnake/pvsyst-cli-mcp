from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pvsyst_auto.workflows import _design_plan, _shade_mppt


class ExceptionNarrowingDiagnosticsTests(unittest.TestCase):
    def _check_fallback(self, target, operation, module, warning):
        with patch(target, side_effect=RuntimeError("bug")), self.assertRaisesRegex(RuntimeError, "bug"):
            operation()
        with patch(target, side_effect=ValueError("bad input")), self.assertLogs(module.__name__, "WARNING") as logs:
            result = operation()
        self.assertTrue(any(warning in line for line in logs.output), logs.output)
        return result

    def test_layout_preview_value_error_logs_and_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Projects").mkdir()
            (root / "Projects" / "demo.VC0").write_text("dummy", encoding="utf-8")
            result = self._check_fallback(
                "pvsyst_auto.workflows.report_layout.extract_vc_layout_preview",
                lambda: _shade_mppt.extract_variant_3d_obstacles(root, "demo.PRJ", "VC0"),
                _shade_mppt, "simplified block parser",
            )
            self.assertEqual(result, [])

    def test_obstacle_profile_value_error_logs_and_falls_back(self) -> None:
        obstacle = dict(kind="building", name="B", x=0.0, y=0.0, z=0.0)
        triangles = self._check_fallback(
            "pvsyst_auto.scene.author.obstacle_profiles", lambda: _shade_mppt._obstacle_dict_to_tris(obstacle),
            _shade_mppt, "generic mesh/box conversion",
        )
        self.assertTrue(triangles)

    def test_component_resolution_value_error_logs_and_falls_back(self) -> None:
        store = type("Store", (), {"components": object()})()
        resolved = {"PAN": {"name": "m.PAN"}, "OND": {"name": "i.OND"}}
        with patch.object(_design_plan, "discover_design_inputs", return_value={"resolved_components": resolved}):
            result = self._check_fallback(
                "pvsyst_auto.engineering.sizing._resolve_loose_component",
                lambda: _design_plan._resolve_pan_ond_fast(store, {"file_name": "m.PAN"}, {"file_name": "i.OND"}),
                _design_plan, "workspace component discovery",
            )
        self.assertEqual(result, (resolved["PAN"], resolved["OND"]))


if __name__ == "__main__":
    unittest.main()
