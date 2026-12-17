"""Unit tests for v0.77.0 CAD coverage ledger and zero silent truncation."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from pvsyst_auto.scene._cad_coverage import AmbiguousDxfBoundaryError, merge_obstacles
from pvsyst_auto.scene.dxf_import import parse_ascii_dxf


def _lwpoly(layer: str, pts: list[tuple[float, float]], *, elev: float = 0.0, thickness: float = 0.0) -> str:
    lines = ["0", "LWPOLYLINE", "8", layer, "90", str(len(pts)), "70", "1"]
    if elev:
        lines.extend(["38", f"{elev:.3f}"])
    if thickness:
        lines.extend(["39", f"{thickness:.3f}"])
    for x, y in pts:
        lines.extend(["10", f"{x:.3f}", "20", f"{y:.3f}"])
    return "\n".join(lines)


def _dxf(entities: list[str]) -> str:
    return "\n".join([
        "0", "SECTION", "2", "HEADER", "9", "$INSUNITS", "70", "6", "0", "ENDSEC",
        "0", "SECTION", "2", "ENTITIES", *entities, "0", "ENDSEC", "0", "EOF", "",
    ])


class V077CadCoverageTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name)
        (self.ws / "UserData").mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    def _write_dxf(self, name: str, entities: list[str]) -> str:
        (self.ws / "UserData" / name).write_text(_dxf(entities), encoding="utf-8")
        return name

    def test_obstacle_overflow_63_64_65_and_inline_merge_rejects(self):
        boundary = _lwpoly("BOUNDARY", [(0, 0), (200, 0), (200, 200), (0, 200)])
        for count in (63, 64):
            obs = [
                _lwpoly("OBSTACLE", [(i * 2.0, 0), (i * 2.0 + 1.0, 0), (i * 2.0 + 1.0, 1.0), (i * 2.0, 1.0)], elev=5.0)
                for i in range(count)
            ]
            parsed = parse_ascii_dxf(self.ws, self._write_dxf(f"obs_{count}.dxf", [boundary, *obs]))
            self.assertEqual(len(parsed["obstacles"]), count)
            cov = parsed["cad_coverage"]
            self.assertEqual(cov["candidate_obstacles"], count)
            self.assertEqual(cov["accepted_obstacles"], count)
            self.assertEqual(cov["fidelity"], "full")
            if count == 64:
                with self.assertRaisesRegex(ValueError, "exceed the maximum of 64"):
                    merge_obstacles(parsed["obstacles"], [{"kind": "box", "name": "NeighborTower"}])

        obs_65 = [
            _lwpoly("OBSTACLE", [(i * 2.0, 0), (i * 2.0 + 1.0, 0), (i * 2.0 + 1.0, 1.0), (i * 2.0, 1.0)], elev=5.0)
            for i in range(65)
        ]
        with self.assertRaisesRegex(ValueError, "exceed the maximum of 64"):
            parse_ascii_dxf(self.ws, self._write_dxf("obs_65.dxf", [boundary, *obs_65]))

    def test_multi_building_dxf_requires_explicit_selection_and_discloses_assumed_height(self):
        b1 = _lwpoly("ROOF_A", [(0, 0), (40, 0), (40, 30), (0, 30)])
        b2 = _lwpoly("ROOF_B", [(60, 0), (100, 0), (100, 30), (60, 30)])
        flat_obs = _lwpoly("OBSTACLE", [(10, 10), (12, 10), (12, 12), (10, 12)])
        name = self._write_dxf("multi_bldg.dxf", [b1, b2, flat_obs])
        with self.assertRaises(AmbiguousDxfBoundaryError) as ctx:
            parse_ascii_dxf(self.ws, name)
        self.assertEqual(ctx.exception.cad_coverage["boundary_selection_basis"], "ambiguous")

        selected = parse_ascii_dxf(self.ws, name, dxf_layers={"boundary": ["ROOF_B"], "obstacles": ["OBSTACLE"]})
        self.assertAlmostEqual(selected["site_area_m2"], 1200.0, places=1)
        cov = selected["cad_coverage"]
        self.assertEqual(cov["boundary_selection_basis"], "explicit_layer")
        self.assertEqual(cov["fidelity"], "reduced")
        self.assertEqual(cov["assumed_height_obstacles"], 1)
        self.assertIn("obstacle_height_assumed", cov["reduction_reasons"])


if __name__ == "__main__":
    unittest.main()
