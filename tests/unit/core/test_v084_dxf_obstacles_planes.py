"""Tests for batch DXF obstacle and exclusion layer binding on multi-plane and gable roofs."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from pvsyst_auto.scene._roof_dxf_planes import resolve_dxf_multiplane_bundle
from pvsyst_auto.workflows._roof_multiplane import plan_multiplane_roof_auto_layout
from pvsyst_auto.workflows.design_selector_roof import normalize_multiplane_selector_site


def _lwpoly(layer: str, pts: list[tuple[float, float]]) -> str:
    lines = ["0", "LWPOLYLINE", "8", layer, "90", str(len(pts)), "70", "1"]
    for x, y in pts:
        lines.extend(["10", f"{x:.4f}", "20", f"{y:.4f}"])
    return "\n".join(lines)


def _write_dxf(path: Path, entities: list[str]) -> Path:
    body = "\n".join(entities)
    text = f"0\nSECTION\n2\nHEADER\n9\n$INSUNITS\n70\n6\n0\nENDSEC\n0\nSECTION\n2\nENTITIES\n{body}\n0\nENDSEC\n0\nEOF\n"
    path.write_text(text, encoding="ascii")
    return path


class DxfObstaclePlanesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name).resolve() / "PVsyst8.1_Data"
        (self.ws / "UserData").mkdir(parents=True, exist_ok=True)
        self.dxf = _write_dxf(
            self.ws / "UserData" / "roof_obs.dxf",
            [
                _lwpoly("ROOF_A", [(0, 0), (24, 0), (24, 14), (0, 14)]),
                _lwpoly("ROOF_B", [(0, 15), (24, 15), (24, 29), (0, 29)]),
                _lwpoly("HVAC_OBS", [(10, 5), (14, 5), (14, 9), (10, 9)]),
                _lwpoly("WALKWAY", [(10, 20), (14, 20), (14, 24), (10, 24)]),
            ],
        )
        self.mod_geom = {"width_m": 1.134, "length_m": 2.278, "nom_power": 550.0}

    def test_multiplane_auto_layout_extracts_roof_mounted_obstacles_and_exclusions(self):
        base_cfg = {
            "mode": "roof_flat_tilted",
            "dxf_name": "roof_obs.dxf",
            "planes": [
                {"name": "High", "dxf_layer": "ROOF_A", "eave_height_m": 8.0, "setback_m": 0.5},
                {"name": "Low", "dxf_layer": "ROOF_B", "eave_height_m": 4.0, "setback_m": 0.5},
            ],
            "tilt_deg": 12.0,
            "azimuth_deg": 0.0,
            "pitch_m": 2.4,
            "orientation": "landscape",
        }
        plain = plan_multiplane_roof_auto_layout(
            workspace=self.ws, auto_layout=base_cfg, module_geometry=self.mod_geom, modules_per_string=6,
        )
        with_obs_cfg = {**base_cfg, "dxf_layers": {"obstacles": "HVAC_OBS", "exclusions": "WALKWAY"}}
        with_obs = plan_multiplane_roof_auto_layout(
            workspace=self.ws, auto_layout=with_obs_cfg, module_geometry=self.mod_geom, modules_per_string=6,
        )
        obs = with_obs["obstacles"] or []
        self.assertEqual(len(obs), 1)
        zs = [v[2] for v in obs[0]["vertices"]]
        self.assertAlmostEqual(min(zs), 8.0, places=4)
        self.assertAlmostEqual(max(zs), 9.5, places=4)
        self.assertLess(with_obs["summary"]["total_modules"], plain["summary"]["total_modules"])
        cov = with_obs["summary"]["cad_coverage"]
        self.assertEqual(cov["dxf_obstacles_extracted"], 1)
        self.assertEqual(cov["dxf_exclusions_extracted"], 1)
        self.assertEqual(cov["dxf_obstacles_assumed_height"], 1)

    def test_selector_site_propagates_dxf_obstacles_and_exclusions(self):
        site = {
            "dxf_name": "roof_obs.dxf",
            "dxf_layers": {"obstacles": "HVAC_OBS", "exclusions": "WALKWAY"},
            "planes": [
                {"name": "High", "dxf_layer": "ROOF_A", "eave_height_m": 8.0},
                {"name": "Low", "dxf_layer": "ROOF_B", "eave_height_m": 4.0},
            ],
        }
        ctx = normalize_multiplane_selector_site(site, exclusions=[], obstacles=[], terrain=None, workspace=self.ws)
        self.assertEqual(len(ctx["obstacles"] or ()), 1)
        self.assertEqual(len(ctx["exclusion_zones"] or ()), 1)
        self.assertEqual(ctx["cad_coverage"]["dxf_obstacles_extracted"], 1)
        self.assertEqual(ctx["cad_coverage"]["dxf_exclusions_extracted"], 1)

    def test_fail_closed_rejections(self):
        planes = [
            {"name": "High", "dxf_layer": "ROOF_A", "eave_height_m": 8.0},
            {"name": "Low", "dxf_layer": "ROOF_B", "eave_height_m": 4.0},
        ]
        with self.assertRaisesRegex(ValueError, "obstacles"):
            resolve_dxf_multiplane_bundle(self.ws, {"dxf_name": "roof_obs.dxf", "planes": planes, "dxf_layers": {"bogus": "X"}})
        with self.assertRaisesRegex(ValueError, "overlaps"):
            resolve_dxf_multiplane_bundle(self.ws, {"dxf_name": "roof_obs.dxf", "planes": planes, "dxf_layers": {"obstacles": "ROOF_A"}})
        # > 64 obstacles rejected
        many = [_lwpoly("ROOF_A", [(0, 0), (100, 0), (100, 100), (0, 100)]),
                _lwpoly("ROOF_B", [(0, 105), (100, 105), (100, 205), (0, 205)])]
        for i in range(65):
            x = (i % 10) * 5.0 + 1.0
            y = (i // 10) * 5.0 + 1.0
            many.append(_lwpoly("MANY_OBS", [(x, y), (x + 2, y), (x + 2, y + 2), (x, y + 2)]))
        _write_dxf(self.ws / "UserData" / "too_many.dxf", many)
        with self.assertRaisesRegex(ValueError, "64"):
            plan_multiplane_roof_auto_layout(
                workspace=self.ws,
                auto_layout={"mode": "roof_flat_tilted", "dxf_name": "too_many.dxf",
                             "dxf_layers": {"obstacles": "MANY_OBS"}, "planes": planes,
                             "tilt_deg": 10.0, "pitch_m": 2.4},
                module_geometry=self.mod_geom,
                modules_per_string=6,
            )


if __name__ == "__main__":
    unittest.main()
