"""Regression tests for GitHub Issue #309."""
from __future__ import annotations

import math
import unittest

from pvsyst_auto.scene.cad_import import COLLADA_141_NS, parse_pvc_141, read_cad_scene_preview
from pvsyst_auto.scene.dome import build_dome_3d_shading, dome_footprint_depth_m
from pvsyst_auto.scene.dxf_import import parse_ascii_dxf
from pvsyst_auto.scene.exclusions import point_in_polygon, rect_overlaps_polygon
from pvsyst_auto.scene.reader import plan_ground_polygon_layout
from pvsyst_auto.scene.terrain import build_terrain_mesh, drape_shed_tables_on_terrain
from pvsyst_auto.workflows.design import prepare_design_project
from pvsyst_auto.workflows.report_layout import _table_corners_3d, build_layout_figures, resolve_report_layout
from tests.unit.core.test_bifacial_utility import UtilityWorkspace, _FakeUtilityCLI


def _make_sloped_pvc(
    *,
    long_s: float = 20.0,
    larg_s: float = 4.0,
    tilt_deg: float = 20.0,
    azimuth_deg: float = 0.0,
    base_slope_deg: float = 6.0,
    cols: int = 2,
    rows: int = 1,
) -> str:
    """Build COLLADA 1.4.1 fixed tables transformed using the exact PVsyst BaseSlope + Tilt + Azimuth basis."""
    geoms, insts = [], []
    pitch = 10.0
    for r in range(rows):
        for c in range(cols):
            gid = f"Sloped_{r}_{c}"
            ox = c * (long_s + 2.0) + 0.5 * long_s
            oy = r * pitch + 5.0
            oz = 0.8
            corners = [(-x, -y, z) for x, y, z in _table_corners_3d({
                "kind": "fixed",
                "origin_m": [ox, oy, oz],
                "long_shed_m": long_s,
                "larg_shed_m": larg_s,
                "tilt_deg": tilt_deg,
                "azimuth_deg": azimuth_deg,
                "base_slope_deg": base_slope_deg,
                "type_origine": 2,
            })]
            bot = [(x, y, z - 0.05) for x, y, z in corners]
            flt = " ".join(f"{v:.6f}" for p in (*corners, *bot) for v in p)
            geoms.append(f"""
    <geometry id="{gid}">
      <mesh>
        <source id="{gid}-pos"><float_array id="{gid}-arr" count="24">{flt}</float_array></source>
        <vertices id="{gid}-v"><input semantic="POSITION" source="#{gid}-pos" /></vertices>
        <triangles material="Material0" count="2"><input semantic="VERTEX" source="#{gid}-v" offset="0" /><p>0 1 2 0 2 3</p></triangles>
        <frame_parameters>
          <module_width>1000</module_width><module_height>1980</module_height>
          <module_x_spacing>20</module_x_spacing><module_y_spacing>20</module_y_spacing>
        </frame_parameters>
      </mesh>
    </geometry>""")
            insts.append(f'<instance_geometry url="#{gid}" />')
    return f"""<?xml version="1.0" encoding="utf-8"?>
<COLLADA xmlns="{COLLADA_141_NS}" version="1.4.1">
  <asset><unit meter="1.0" name="meter" /></asset>
  <library_geometries>{"".join(geoms)}</library_geometries>
  <library_visual_scenes><visual_scene id="Scene">
    <node id="PVcase">{"".join(insts)}</node>
  </visual_scene></library_visual_scenes>
</COLLADA>"""


class Issue309RegressionsTests(UtilityWorkspace):
    def setUp(self) -> None:
        super().setUp()
        self.cli = _FakeUtilityCLI(self.ws, year=2024, nominal_dc_kw=52.8, use_sfi_writer=False)

    def test_type_origine2_footprints_stay_inside_site_and_clear_exclusions(self) -> None:
        site = [[0.0, 0.0], [30.0, 0.0], [30.0, 25.0], [0.0, 25.0]]
        excl = [[[0.0, 6.5], [30.0, 6.5], [30.0, 9.9], [0.0, 9.9]]]

        shed_plan = plan_ground_polygon_layout(
            site, tilt_deg=20.0, azimuth_deg=0.0, pitch_m=10.0,
            module_width_m=1.032, module_length_m=1.996, module_rows=2,
            setback_m=0.0, exclusion_zones=excl,
        )
        for tbl in shed_plan["tables"]:
            corners = _table_corners_3d({**tbl, "kind": "fixed", "type_origine": 2})
            for cx, cy, _ in corners:
                self.assertTrue(-1e-6 <= cx <= 30.0 + 1e-6 and -1e-6 <= cy <= 25.0 + 1e-6, corners)
            self.assertFalse(rect_overlaps_polygon(
                min(c[0] for c in corners), max(c[0] for c in corners),
                min(c[1] for c in corners), max(c[1] for c in corners),
                [(p[0], p[1]) for p in excl[0]], tol=1e-4,
            ))

        # Sloped ground_sheds with BaseSlope=6.0 keeps all projected corners inside [0, 30] x [0, 25]
        sloped_plan = plan_ground_polygon_layout(
            site, tilt_deg=20.0, azimuth_deg=0.0, pitch_m=10.0,
            module_width_m=1.0, module_length_m=2.0, module_rows=2,
            setback_m=0.0, max_table_columns=4, base_slope_deg=6.0,
        )
        for tbl in sloped_plan["tables"]:
            for cx, cy, _ in _table_corners_3d({**tbl, "kind": "fixed", "type_origine": 2}):
                self.assertTrue(-1e-6 <= cx <= 30.0 + 1e-6 and -1e-6 <= cy <= 25.0 + 1e-6, (tbl, cx, cy))

        # Terrain draping that would increase slope near edge clamps so draped corners stay inside site_polygon
        sloped_mesh = build_terrain_mesh({"points": [(0.0, 0.0, 0.0), (30.0, 0.0, 4.5), (30.0, 25.0, 4.5), (0.0, 25.0, 0.0)]})
        base_plan = plan_ground_polygon_layout(
            site, tilt_deg=20.0, azimuth_deg=0.0, pitch_m=10.0,
            module_width_m=1.0, module_length_m=2.0, module_rows=2,
            setback_m=0.0, max_table_columns=4, base_slope_deg=0.0,
        )
        draped = drape_shed_tables_on_terrain(
            base_plan["tables"], sloped_mesh, ground_clearance_m=0.8, follow_slope=True, site_polygon=site, setback_m=0.0,
        )
        for tbl in draped:
            for cx, cy, _ in _table_corners_3d({**tbl, "kind": "fixed", "type_origine": 2}):
                self.assertTrue(-1e-6 <= cx <= 30.0 + 1e-6 and -1e-6 <= cy <= 25.0 + 1e-6, (tbl, cx, cy))

        # Round-2 Medium #5: Oversized table with orig_slope=35° must NOT bypass max_base_slope_deg=5°
        narrow_site = [[0.0, 0.0], [9.0, 0.0], [9.0, 15.0], [0.0, 15.0]]
        flat_mesh = build_terrain_mesh({"points": [(0.0, 0.0, 0.0), (9.0, 0.0, 0.0), (9.0, 15.0, 0.0), (0.0, 15.0, 0.0)]})
        oversize_tbl = [{
            "name": "Wide35", "origin_m": [0.3, 8.0, 0.8], "long_shed_m": 10.18, "larg_shed_m": 4.0,
            "tilt_deg": 0.0, "azimuth_deg": 0.0, "base_slope_deg": 35.0,
        }]
        with self.assertRaisesRegex(ValueError, "permitted base_slope_deg"):
            drape_shed_tables_on_terrain(
                oversize_tbl, flat_mesh, ground_clearance_m=0.8, follow_slope=True,
                max_base_slope_deg=5.0, site_polygon=narrow_site, setback_m=0.0,
            )

        # Round-3 M4: Interior feasible base_slope_deg (~10 deg) discovered even when 0, -max, +max all fail
        m4_flat = build_terrain_mesh({"points": [(0.0, 0.0, 0.0), (20.0, 0.0, 0.0), (20.0, 20.0, 0.0), (0.0, 20.0, 0.0)]})
        m4_poly = [[-5.2723351203949, 0.0], [4.92503876506104, 0.0], [4.92503876506104, 5.0], [-5.2723351203949, 5.0]]
        m4_tbl = [{"name": "M4Interior", "origin_m": [0.0, 4.0, 0.8], "long_shed_m": 10.0, "larg_shed_m": 4.0,
                   "tilt_deg": 30.0, "azimuth_deg": 0.0, "base_slope_deg": 0.0}]
        m4_draped = drape_shed_tables_on_terrain(
            m4_tbl, m4_flat, ground_clearance_m=0.8, follow_slope=True,
            max_base_slope_deg=20.0, site_polygon=m4_poly, setback_m=0.0,
        )
        self.assertLessEqual(abs(m4_draped[0]["base_slope_deg"]), 20.0)
        self.assertGreater(m4_draped[0]["base_slope_deg"], 9.0)
        for cx, cy, _ in _table_corners_3d({**m4_draped[0], "kind": "fixed", "type_origine": 2}):
            self.assertTrue(-5.2723351203949 - 1e-6 <= cx <= 4.92503876506104 + 1e-6 and -1e-6 <= cy <= 5.0 + 1e-6, (cx, cy))

        # Narrow off-grid interior feasible window around 10.12 deg (< 0.1 deg wide, between 0.25 deg samples)
        cs_off = _table_corners_3d({**m4_tbl[0], "kind": "fixed", "type_origine": 2, "base_slope_deg": 10.12})
        off_poly = [[min(c[0] for c in cs_off) - 0.0005, 0.0], [max(c[0] for c in cs_off) + 0.0005, 0.0],
                    [max(c[0] for c in cs_off) + 0.0005, 5.0], [min(c[0] for c in cs_off) - 0.0005, 5.0]]
        off_draped = drape_shed_tables_on_terrain(
            m4_tbl, m4_flat, ground_clearance_m=0.8, follow_slope=True,
            max_base_slope_deg=20.0, site_polygon=off_poly, setback_m=0.0,
        )
        for cx, cy, _ in _table_corners_3d({**off_draped[0], "kind": "fixed", "type_origine": 2}):
            self.assertTrue(off_poly[0][0] - 1e-6 <= cx <= off_poly[1][0] + 1e-6 and -1e-6 <= cy <= 5.0 + 1e-6, (cx, cy))

        # Round-4 M4: Disconnected feasible intervals must return closest feasible slope (3.120 deg, NOT 12.688 deg)
        m4_r4_poly = [[-5.03046698908271, 0.0], [4.992588662127099, 0.0], [4.992588662127099, 5.0], [-5.03046698908271, 5.0]]
        m4_r4_tbl = [{"name": "M4Disconnected", "origin_m": [0.0, 4.0, 0.8], "long_shed_m": 10.0, "larg_shed_m": 4.0,
                      "tilt_deg": 10.0, "azimuth_deg": 0.0, "base_slope_deg": 0.0}]
        m4_r4_draped = drape_shed_tables_on_terrain(
            m4_r4_tbl, m4_flat, ground_clearance_m=0.8, follow_slope=True,
            max_base_slope_deg=20.0, site_polygon=m4_r4_poly, setback_m=0.0,
        )
        self.assertEqual(m4_r4_draped[0]["base_slope_deg"], 3.12)
        for cx, cy, _ in _table_corners_3d({**m4_r4_draped[0], "kind": "fixed", "type_origine": 2}):
            self.assertTrue(-5.03046698908271 - 1e-6 <= cx <= 4.992588662127099 + 1e-6 and -1e-6 <= cy <= 5.0 + 1e-6, (cx, cy))

        # Round-5 M1: Collinear vertex on horizontal rectangle boundary at zero setback must not prune feasible slopes
        r5_poly = [
            [-5.274130270986298, 0.5359003848622451],
            [0.0, 0.5359003848622451],
            [4.922709527304709, 0.5359003848622451],
            [4.922709527304709, 5.0],
            [-5.274130270986298, 5.0],
        ]
        r5_tbl = [{"name": "R5Collinear", "origin_m": [0.0, 4.0, 0.8], "long_shed_m": 10.0, "larg_shed_m": 4.0,
                   "tilt_deg": 30.0, "azimuth_deg": 0.0, "base_slope_deg": 0.0}]
        r5_draped = drape_shed_tables_on_terrain(
            r5_tbl, m4_flat, ground_clearance_m=0.8, follow_slope=True,
            max_base_slope_deg=20.0, site_polygon=r5_poly, setback_m=0.0,
        )
        self.assertEqual(r5_draped[0]["base_slope_deg"], 10.088)
        for cx, cy, _ in _table_corners_3d({**r5_draped[0], "kind": "fixed", "type_origine": 2}):
            self.assertTrue(
                -5.274130270986298 - 3e-6 <= cx <= 4.922709527304709 + 3e-6
                and 0.5359003848622451 - 3e-6 <= cy <= 5.0 + 3e-6,  # 2e-6 boundary eps + 1e-6 float slack
                (cx, cy),
            )

        # Round-3 L1: Quantized base_slope_deg never exceeds max_base_slope_deg (e.g. +/-5.5555 -> +/-5.555)
        dz_l1 = math.tan(math.radians(5.5555)) * 20.0
        for sign, expected_s in ((1.0, 5.555), (-1.0, -5.555)):
            m_l1 = build_terrain_mesh({"points": [(-10.0, 0.0, 0.0), (10.0, 0.0, sign * dz_l1),
                                                  (10.0, 10.0, sign * dz_l1), (-10.0, 10.0, 0.0)]})
            l1_draped = drape_shed_tables_on_terrain(
                [{"name": "L1", "origin_m": [0.0, 4.0, 0.8], "long_shed_m": 10.0, "larg_shed_m": 4.0,
                  "tilt_deg": 20.0, "azimuth_deg": 0.0, "base_slope_deg": 0.0}],
                m_l1, ground_clearance_m=0.8, follow_slope=True, max_base_slope_deg=5.5555,
            )
            self.assertEqual(l1_draped[0]["base_slope_deg"], expected_s)
            self.assertLessEqual(abs(l1_draped[0]["base_slope_deg"]), 5.5555)

        _, dome_plan = build_dome_3d_shading(
            site_polygon=site, terrain_mesh=None, terrain_opts=None,
            shed_count=2, pitch_m=10.0, tilt_deg=20.0, azimuth_deg=0.0,
            base_slope_deg=0.0, top_spacing_m=0.2, module_rows=2, module_columns=10,
            module_width_m=1.032, module_length_m=1.996, module_name="Bifi",
            module_orient="moPortrait", spacing_x_m=0.02, spacing_y_m=0.02,
            setback_m=0.0, ground_clearance_m=0.5, max_table_columns=None,
            exclusion_zones=excl,
        )
        dome_depth = dome_footprint_depth_m(dome_plan["tables"][0]["larg_shed_m"], 20.0, 0.2)
        for tbl in dome_plan["tables"]:
            ox, oy, _ = tbl["origin_m"]
            half_u = 0.5 * tbl["long_shed_m"]
            self.assertGreaterEqual(oy - dome_depth, -1e-6)
            self.assertLessEqual(oy, 25.0 + 1e-6)
            self.assertFalse(rect_overlaps_polygon(ox - half_u, ox + half_u, oy - dome_depth, oy, [(p[0], p[1]) for p in excl[0]], tol=1e-4))

    def test_type_origine1_house_rooftop_aligns_over_roof_mesh(self) -> None:
        # Roof spanning X in [0, 10], Y in [0, 5]; TypeOrigine=1 origin at top-right (10, 5)
        corners = _table_corners_3d({
            "kind": "fixed",
            "origin_m": [10.0, 5.0, 3.0],
            "long_shed_m": 8.0,
            "larg_shed_m": 3.0,
            "tilt_deg": 20.0,
            "azimuth_deg": 0.0,
            "type_origine": 1,
        })
        xs = [c[0] for c in corners]
        ys = [c[1] for c in corners]
        self.assertGreaterEqual(min(xs), 0.0)
        self.assertLessEqual(max(xs), 10.0)
        self.assertGreaterEqual(min(ys), 0.0)
        self.assertLessEqual(max(ys), 5.0)
        self.assertAlmostEqual(min(xs), 2.0, places=6)
        self.assertAlmostEqual(max(xs), 10.0, places=6)

if __name__ == "__main__":
    unittest.main()
