"""v0.83 selector DXF layer binding coverage."""
from __future__ import annotations

import json
import math
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from pvsyst_auto.scene._roof_dxf_planes import resolve_dxf_plane_specs
from pvsyst_auto.workflows.design_selector import compare_design_options
from pvsyst_auto.workflows.design_selector_roof import normalize_multiplane_selector_site
from tests.unit.workflows.test_design_selector import _base_spec, _selector_workspace
from tests.unit.workflows.test_v079_selector_roof_planes import RoofCli


def rect(x, y, w, h):
    return [(x, y), (x + w, y), (x + w, y + h), (x, y + h)]


class SelectorDxfPlanesV083(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name).resolve() / "PVsyst8.1_Data"
        (self.ws / "UserData").mkdir(parents=True)
        self.write_dxf(
            [
                ("ROOF_HIGH", rect(5, 5, 10, 10)),
                ("ROOF_LOW", rect(30, 0, 25, 30)),
                ("ROOF_HIGH", rect(0, 0, 25, 30)),
            ]
        )

    def write_dxf(self, rings):
        pairs = [
            (0, "SECTION"), (2, "HEADER"), (9, "$INSUNITS"), (70, 4),
            (0, "ENDSEC"), (0, "SECTION"), (2, "ENTITIES"),
        ]
        for layer, ring in rings:
            pairs.extend([(0, "LWPOLYLINE"), (8, layer), (90, len(ring)), (70, 1)])
            for x, y in ring:
                pairs.extend([(10, x * 1000), (20, y * 1000)])
        pairs.extend([(0, "ENDSEC"), (0, "EOF")])
        (self.ws / "UserData" / "site.dxf").write_text(
            "".join(f"{group}\n{value}\n" for group, value in pairs), encoding="ascii"
        )

    def test_stepped_planes_bind_hole_before_validation(self):
        site = {
            "dxf_name": "site.dxf",
            "planes": [
                {"name": "High", "dxf_layer": "roof_high", "eave_height_m": 9.0},
                {"name": "Low", "dxf_layer": "ROOF_LOW", "eave_height_m": 4.0},
            ],
        }
        original = deepcopy(site)
        ctx = normalize_multiplane_selector_site(
            site, exclusions=[], obstacles=[], terrain=None, workspace=self.ws
        )
        self.assertEqual(site, original)
        self.assertEqual(ctx["source_mode"], "dxf_planes")
        self.assertEqual(ctx["cad_coverage"]["planes_bound"], ["High", "Low"])
        self.assertEqual(ctx["cad_coverage"]["holes_extracted"], 1)
        self.assertEqual(len(ctx["planes"][0]["exclusion_zones"]), 1)
        self.assertNotIn(str(self.ws), json.dumps(ctx["cad_coverage"]))
        _, cli, store = _selector_workspace(str(self.ws.parent), RoofCli)
        spec = _base_spec(site=site, architectures=["roof_flat_tilted"], include_density_variants=False)
        plan = compare_design_options(cli, store, spec=spec, dry_run=True)
        self.assertEqual(plan["status"], "ready", (plan["issues"], plan["rejected_candidates"]))
        self.assertEqual(plan["site_summary"]["cad_coverage"], ctx["cad_coverage"])

    def test_opposite_gable_slopes_y_use_resolved_polygons(self):
        self.write_dxf(
            [
                ("ROOF_EAST", rect(20, 0, 20, 30)),
                ("ROOF_WEST", rect(0, 0, 20, 30)),
            ]
        )
        ctx = normalize_multiplane_selector_site(
            {
                "dxf_name": "site.dxf",
                "gable_ridge_axis": "y",
                "planes": [
                    {
                        "name": "East", "dxf_layer": "ROOF_EAST",
                        "roof_azimuth_deg": -90, "roof_tilt_deg": 15, "eave_height_m": 4,
                    },
                    {
                        "name": "West", "dxf_layer": "ROOF_WEST",
                        "roof_azimuth_deg": 90, "roof_tilt_deg": 15, "eave_height_m": 4,
                    },
                ],
            },
            exclusions=[], obstacles=[], terrain=None, workspace=self.ws,
        )
        self.assertEqual(ctx["source_mode"], "dxf_planes")
        self.assertEqual(ctx["gable_ridge_axis"], "y")
        self.assertTrue(math.isfinite(ctx["site_area_m2"]))
        self.assertGreater(ctx["site_area_m2"], 0)
        self.assertEqual(ctx["cad_coverage"]["planes_bound"], ["East", "West"])
        self.assertEqual([p["roof_polygon"][0] for p in ctx["planes"]], [(20.0, 0.0), (0.0, 0.0)])

    def test_binding_fail_closed(self):
        plane = {"name": "A", "dxf_layer": "ROOF_HIGH"}
        with self.assertRaisesRegex(ValueError, "requires auto_layout.dxf_name"):
            normalize_multiplane_selector_site(
                {"planes": [plane, {"name": "B", "length_m": 4, "width_m": 4}]},
                exclusions=[], obstacles=[], terrain=None, workspace=self.ws,
            )
        with self.assertRaisesRegex(ValueError, "requires a workspace"):
            normalize_multiplane_selector_site(
                {"dxf_name": "site.dxf", "planes": [plane, {"name": "B", "dxf_layer": "ROOF_LOW"}]},
                exclusions=[], obstacles=[], terrain=None, workspace=None,
            )
        with self.assertRaisesRegex(ValueError, "at least one plane with dxf_layer"):
            normalize_multiplane_selector_site(
                {"dxf_name": "site.dxf", "planes": [
                    {"name": "A", "length_m": 4, "width_m": 4},
                    {"name": "B", "length_m": 4, "width_m": 4},
                ]},
                exclusions=[], obstacles=[], terrain=None, workspace=self.ws,
            )
        with self.assertRaises(ValueError):
            resolve_dxf_plane_specs(
                self.ws,
                {"dxf_name": "../evil.dxf", "planes": [plane, {"name": "B", "dxf_layer": "ROOF_LOW"}]},
            )
        with self.assertRaises(ValueError):
            resolve_dxf_plane_specs(
                self.ws,
                {"dxf_name": "site.dxf", "planes": [{"name": "A", "dxf_layer": ""}, {"name": "B"}]},
            )


if __name__ == "__main__":
    unittest.main()
