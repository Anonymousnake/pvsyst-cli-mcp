"""Regression tests for GitHub Issue #309."""
from __future__ import annotations

import math
from pathlib import Path
import tempfile
import unittest

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.scene.cad_import import COLLADA_141_NS, parse_pvc_141, read_cad_scene_preview
from pvsyst_auto.scene.dome import build_dome_3d_shading, dome_footprint_depth_m
from pvsyst_auto.scene.dxf_import import parse_ascii_dxf
from pvsyst_auto.scene.exclusions import point_in_polygon, rect_overlaps_polygon
from pvsyst_auto.scene.reader import plan_ground_polygon_layout
from pvsyst_auto.scene.terrain import build_terrain_mesh, drape_shed_tables_on_terrain
from pvsyst_auto.workflows.design import prepare_design_project
from pvsyst_auto.workflows.report_layout import _table_corners_3d, build_layout_figures, resolve_report_layout
from tests._fixtures import init_full_workspace
from tests.unit.core.test_bifacial_utility import UTILITY_OND, UTILITY_PAN, _FakeUtilityCLI
from tests.unit.core.test_synthesize import MET_TEXT, SITE_TEXT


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


class Issue309RegressionsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ws = init_full_workspace(Path(self._tmp.name))
        (self.ws / "Sites" / "Geneva_MN90.SIT").write_text(SITE_TEXT, encoding="utf-8")
        (self.ws / "Meteo" / "Geneva_MN90_SYN.MET").write_text(MET_TEXT, encoding="utf-8")
        (self.ws / "ComposPV" / "PVmodules" / "Bifi440.PAN").write_text(UTILITY_PAN, encoding="utf-8")
        (self.ws / "ComposPV" / "Inverters" / "Inv50.OND").write_text(UTILITY_OND, encoding="utf-8")
        self.components = ComponentStore(self.ws)
        self.store = VariantStore(self.ws, self.components)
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

    def test_sloped_pvc_recovers_axes_without_double_counting_base_slope(self) -> None:
        (self.ws / "UserData" / "Sloped20.pvc").write_text(
            _make_sloped_pvc(long_s=20.0, larg_s=4.0, tilt_deg=20.0, azimuth_deg=0.0, base_slope_deg=6.0, cols=4),
            encoding="utf-8",
        )
        parsed = parse_pvc_141(self.ws, "Sloped20.pvc")
        tbl = parsed["tables"][0]
        self.assertAlmostEqual(tbl["long_shed_m"], 20.0, places=3)
        self.assertAlmostEqual(tbl["larg_shed_m"], 4.0, places=3)
        self.assertAlmostEqual(tbl["tilt_deg"], 20.0, places=2)
        self.assertAlmostEqual(tbl["azimuth_deg"], 0.0, places=2)
        self.assertAlmostEqual(tbl["base_slope_deg"], 6.0, places=2)
        self.assertAlmostEqual(parsed["dominant_azimuth_deg"], 0.0, places=2)

        # Flat tilt=0 on sloped ground should not swap long_shed and larg_shed (both 20m and shorter 8m frames)
        for fname, long_s in (("SlopedFlat.pvc", 20.0), ("SlopedFlat8m.pvc", 8.0)):
            (self.ws / "UserData" / fname).write_text(
                _make_sloped_pvc(long_s=long_s, larg_s=4.0, tilt_deg=0.0, azimuth_deg=0.0, base_slope_deg=6.0),
                encoding="utf-8",
            )
            parsed_flat = parse_pvc_141(self.ws, fname)
            flat = parsed_flat["tables"][0]
            self.assertAlmostEqual(flat["long_shed_m"], long_s, places=3, msg=fname)
            self.assertAlmostEqual(flat["larg_shed_m"], 4.0, places=3, msg=fname)
            self.assertAlmostEqual(flat["tilt_deg"], 0.0, places=2, msg=fname)
            self.assertAlmostEqual(flat["base_slope_deg"], 6.0, places=2, msg=fname)
            self.assertAlmostEqual(flat["azimuth_deg"], 0.0, places=2, msg=fname)
            self.assertTrue(parsed_flat["warnings"], msg=fname)

        # Explicit tilt metadata resolves ambiguity cleanly with empty warnings
        explicit_xml = _make_sloped_pvc(long_s=8.0, larg_s=4.0, tilt_deg=0.0, azimuth_deg=0.0, base_slope_deg=6.0, cols=1).replace(
            "<module_width>1000</module_width>", "<module_width>1000</module_width><tilt>0.0</tilt>",
        )
        (self.ws / "UserData" / "SlopedFlatExplicit.pvc").write_text(explicit_xml, encoding="utf-8")
        exp_parsed = parse_pvc_141(self.ws, "SlopedFlatExplicit.pvc")
        self.assertAlmostEqual(exp_parsed["tables"][0]["long_shed_m"], 8.0, places=3)
        self.assertAlmostEqual(exp_parsed["tables"][0]["tilt_deg"], 0.0, places=2)
        self.assertEqual(exp_parsed["warnings"], [])

        # Round-2 Medium #4: level-chord zero-tilt 8x4 frame on 6° base slope with declared azimuth 180° + portrait orient
        # resolves direction flip (az=180°, slope=+6°), 2x8 portrait grid, and propagates ambiguity warnings through preview & design
        flip_xml = _make_sloped_pvc(long_s=8.0, larg_s=4.0, tilt_deg=0.0, azimuth_deg=180.0, base_slope_deg=6.0, cols=1).replace(
            "<module_height>1980</module_height>", "<module_height>2000</module_height>",
        ).replace(
            "<module_x_spacing>20</module_x_spacing>", "<module_x_spacing>0</module_x_spacing>",
        ).replace(
            "<module_y_spacing>20</module_y_spacing>",
            "<module_y_spacing>0</module_y_spacing><tilt>0.0</tilt><azimuth>180.0</azimuth><module_orientation>portrait</module_orientation>",
        )
        (self.ws / "UserData" / "SlopedFlip180.pvc").write_text(flip_xml, encoding="utf-8")
        flip_parsed = parse_pvc_141(self.ws, "SlopedFlip180.pvc")
        ftbl = flip_parsed["tables"][0]
        self.assertAlmostEqual(ftbl["azimuth_deg"], 180.0, places=2)
        self.assertAlmostEqual(ftbl["base_slope_deg"], 6.0, places=2)
        self.assertEqual(ftbl["module_orient"], "moPortrait")
        self.assertEqual((ftbl["module_rows"], ftbl["module_columns"]), (2, 8))
        self.assertEqual(flip_parsed["warnings"], [])

        amb_prev = read_cad_scene_preview(self.components, "SlopedFlat8m.pvc")
        self.assertTrue(amb_prev.get("warnings"))
        self.assertTrue(amb_prev["geometry"].get("warnings"))
        (self.ws / "UserData" / "SlopedFlat8m_8.pvc").write_text(
            _make_sloped_pvc(long_s=8.0, larg_s=4.0, tilt_deg=0.0, azimuth_deg=0.0, base_slope_deg=6.0, cols=8),
            encoding="utf-8",
        )
        amb_prep = prepare_design_project(
            self.cli, self.store, dry_run=True,
            spec={
                "scope": "ground_sheds", "new_project": "AmbPvc.PRJ", "year": 2024,
                "sizing_mode": "auto_from_components",
                "auto_sizing": {"capacity_tolerance_pct": 12.0},
                "target_dc_kw": 52.8, "tilt": 0.0, "azimuth": 0.0,
                "module": {"file_name": "Bifi440.PAN"}, "inverter": {"file_name": "Inv50.OND"},
                "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
                "ground_layout": {"pvc_name": "SlopedFlat8m_8.pvc"},
            },
        )
        self.assertEqual(amb_prep["status"], "ready", amb_prep)
        self.assertTrue(amb_prep["utility_summary"]["cad_import"].get("warnings"))
        self.assertTrue(any("BaseSlope" in w for w in amb_prep["warnings"]))

        # Rotated + sloped case passes prepare_design_project tilt/azimuth consistency check
        (self.ws / "UserData" / "SlopedRot.pvc").write_text(
            _make_sloped_pvc(long_s=20.0, larg_s=4.0, tilt_deg=25.0, azimuth_deg=35.0, base_slope_deg=10.0),
            encoding="utf-8",
        )
        rot = parse_pvc_141(self.ws, "SlopedRot.pvc")
        self.assertAlmostEqual(rot["dominant_tilt_deg"], 25.0, places=2)
        self.assertAlmostEqual(rot["dominant_azimuth_deg"], 35.0, places=2)
        self.assertAlmostEqual(rot["tables"][0]["base_slope_deg"], 10.0, places=2)

        prep = prepare_design_project(
            self.cli, self.store, dry_run=True,
            spec={
                "scope": "ground_sheds",
                "new_project": "SlopedPvc.PRJ",
                "year": 2024,
                "sizing_mode": "auto_from_components",
                "auto_sizing": {"capacity_tolerance_pct": 12.0},
                "target_dc_kw": 52.8,
                "tilt": 20.0,
                "azimuth": 0.0,
                "module": {"file_name": "Bifi440.PAN"},
                "inverter": {"file_name": "Inv50.OND"},
                "weather": {"mode": "existing", "sit_name": "Geneva_MN90.SIT", "met_name": "Geneva_MN90_SYN.MET"},
                "ground_layout": {"pvc_name": "Sloped20.pvc"},
            },
        )
        self.assertEqual(prep["status"], "ready", prep)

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

    def test_dxf_nearly_closed_rounding_and_tiny_z_obstacle(self) -> None:
        # Open curves whose closing gap is 5e-5 (< 1e-4) collapse cleanly;
        # sub-precision 0.004 mm elevation is culled after rounding, 0.5 mm explicit thickness is kept,
        # and unspecified 0 mm elevation/thickness takes the 4.0 m default height.
        dxf = "\n".join([
            "0", "SECTION", "2", "HEADER", "9", "$INSUNITS", "70", "4", "0", "ENDSEC",
            "0", "SECTION", "2", "ENTITIES",
            "0", "LWPOLYLINE", "8", "SITE_BOUNDARY", "70", "0",
            "10", "0", "20", "0", "10", "100000", "20", "0",
            "10", "100000", "20", "100000", "10", "0", "20", "100000", "10", "0.0", "20", "0.05",
            "0", "LWPOLYLINE", "8", "KEEPOUT", "70", "0",
            "10", "10000", "20", "10000", "10", "20000", "20", "10000",
            "10", "20000", "20", "20000", "10", "10000", "20", "20000", "10", "10000.0", "20", "10000.05",
            "0", "LWPOLYLINE", "8", "OBSTACLES", "70", "1", "38", "0.004",
            "10", "-10000", "20", "10000", "10", "-5000", "20", "10000",
            "10", "-5000", "20", "15000", "10", "-10000", "20", "15000",
            "0", "LWPOLYLINE", "8", "OBSTACLES", "70", "1", "38", "0", "39", "0.5",
            "10", "-20000", "20", "10000", "10", "-15000", "20", "10000",
            "10", "-15000", "20", "15000", "10", "-20000", "20", "15000",
            "0", "LWPOLYLINE", "8", "OBSTACLES", "70", "1", "38", "0",
            "10", "-30000", "20", "10000", "10", "-25000", "20", "10000",
            "10", "-25000", "20", "15000", "10", "-30000", "20", "15000",
            "0", "ENDSEC", "0", "EOF",
        ]) + "\n"
        (self.ws / "UserData" / "EdgeMm.dxf").write_text(dxf, encoding="utf-8")
        parsed = parse_ascii_dxf(self.ws, "EdgeMm.dxf")
        self.assertEqual(len(parsed["site_polygon"]), 4)
        self.assertEqual(len(parsed["exclusion_zones"]), 1)
        self.assertEqual(len(parsed["exclusion_zones"][0]), 4)
        self.assertEqual(len(parsed["obstacles"]), 2)
        zs_thin = [v[2] for v in parsed["obstacles"][0]["vertices"]]
        self.assertAlmostEqual(min(zs_thin), 0.0, places=5)
        self.assertAlmostEqual(max(zs_thin), 0.0005, places=5)
        zs_def = [v[2] for v in parsed["obstacles"][1]["vertices"]]
        self.assertAlmostEqual(min(zs_def), 0.0, places=4)
        self.assertAlmostEqual(max(zs_def), 4.0, places=4)

        # Round-2 High #3: explicit thickness=3m overrides 1um vertex Z jitter; 1um without thick culls; 1e-10 flat elevation culls
        dxf_r2 = "\n".join([
            "0", "SECTION", "2", "HEADER", "9", "$INSUNITS", "70", "6", "0", "ENDSEC",
            "0", "SECTION", "2", "ENTITIES",
            "0", "LWPOLYLINE", "8", "SITE_BOUNDARY", "70", "1",
            "10", "0", "20", "0", "10", "100", "20", "0", "10", "100", "20", "100", "10", "0", "20", "100",
            # Explicit 3m thick 3D POLYLINE with [1, 1.000001, 1, 1] -> kept at z=[1, 4]
            "0", "POLYLINE", "8", "OBSTACLES", "66", "1", "70", "9", "39", "3.0",
            "0", "VERTEX", "8", "OBSTACLES", "70", "32", "10", "10", "20", "10", "30", "1.0",
            "0", "VERTEX", "8", "OBSTACLES", "70", "32", "10", "14", "20", "10", "30", "1.000001",
            "0", "VERTEX", "8", "OBSTACLES", "70", "32", "10", "14", "20", "14", "30", "1.0",
            "0", "VERTEX", "8", "OBSTACLES", "70", "32", "10", "10", "20", "14", "30", "1.0",
            "0", "SEQEND",
            # No thickness, 1um Z jitter -> culled
            "0", "POLYLINE", "8", "OBSTACLES", "66", "1", "70", "9",
            "0", "VERTEX", "8", "OBSTACLES", "70", "32", "10", "20", "20", "10", "30", "1.0",
            "0", "VERTEX", "8", "OBSTACLES", "70", "32", "10", "24", "20", "10", "30", "1.000001",
            "0", "VERTEX", "8", "OBSTACLES", "70", "32", "10", "24", "20", "14", "30", "1.0",
            "0", "VERTEX", "8", "OBSTACLES", "70", "32", "10", "20", "20", "14", "30", "1.0",
            "0", "SEQEND",
            # Flat 1e-10 elevation without thickness -> culled (NOT 4m fabricated obstacle)
            "0", "LWPOLYLINE", "8", "OBSTACLES", "70", "1", "38", "1e-10",
            "10", "30", "20", "10", "10", "34", "20", "10", "10", "34", "20", "14", "10", "30", "20", "14",
            "0", "ENDSEC", "0", "EOF",
        ]) + "\n"
        (self.ws / "UserData" / "PolyZPrec.dxf").write_text(dxf_r2, encoding="utf-8")
        r2_parsed = parse_ascii_dxf(self.ws, "PolyZPrec.dxf")
        self.assertEqual(len(r2_parsed["obstacles"]), 1)
        zs_r2 = [v[2] for v in r2_parsed["obstacles"][0]["vertices"]]
        self.assertAlmostEqual(min(zs_r2), 1.0, places=5)
        self.assertAlmostEqual(max(zs_r2), 4.0, places=5)

        # Round-7 Medium #1: Reversed DXF extrusion normal (0, 0, -1) preserves signed Z direction
        dxf_r7 = "\n".join([
            "0", "SECTION", "2", "HEADER", "9", "$INSUNITS", "70", "6", "0", "ENDSEC",
            "0", "SECTION", "2", "ENTITIES",
            "0", "LWPOLYLINE", "8", "SITE_BOUNDARY", "70", "1",
            "10", "0", "20", "0", "10", "100", "20", "0", "10", "100", "20", "100", "10", "0", "20", "100",
            # LWPOLYLINE at elev=0, thick=-2, extrusion=(0,0,-1) -> world thick=+2 -> Z in [0, 2]
            "0", "LWPOLYLINE", "8", "OBSTACLES", "70", "1", "38", "0", "39", "-2",
            "210", "0", "220", "0", "230", "-1",
            "10", "10", "20", "10", "10", "14", "20", "10", "10", "14", "20", "14", "10", "10", "20", "14",
            # LWPOLYLINE at OCS elev=-2 (world Z=+2), thick=+2, extrusion=(0,0,-1) -> world thick=-2 -> Z in [0, 2]
            "0", "LWPOLYLINE", "8", "OBSTACLES", "70", "1", "38", "-2", "39", "2",
            "210", "0", "220", "0", "230", "-1",
            "10", "20", "20", "10", "10", "24", "20", "10", "10", "24", "20", "14", "10", "20", "20", "14",
            # CIRCLE at cz=0, r=2, thick=-2, extrusion=(0,0,-1) -> world thick=+2 -> Z in [0, 2]
            "0", "CIRCLE", "8", "OBSTACLES", "10", "32", "20", "12", "30", "0", "39", "-2", "40", "2",
            "210", "0", "220", "0", "230", "-1",
            "0", "ENDSEC", "0", "EOF",
        ]) + "\n"
        (self.ws / "UserData" / "RevExtr.dxf").write_text(dxf_r7, encoding="utf-8")
        r7_parsed = parse_ascii_dxf(self.ws, "RevExtr.dxf")
        self.assertEqual(len(r7_parsed["obstacles"]), 3)
        for obs in r7_parsed["obstacles"]:
            zs_obs = [v[2] for v in obs["vertices"]]
            self.assertAlmostEqual(min(zs_obs), 0.0, places=5, msg=obs["name"])
            self.assertAlmostEqual(max(zs_obs), 2.0, places=5, msg=obs["name"])

        # Round-8 M1 & M2: Tilted/horizontal DXF extrusions preserve 3D displacement; stitched ARCs preserve elev & thick
        dxf_r8 = "\n".join([
            "0", "SECTION", "2", "HEADER", "9", "$INSUNITS", "70", "6", "0", "ENDSEC",
            "0", "SECTION", "2", "ENTITIES",
            "0", "LWPOLYLINE", "8", "SITE_BOUNDARY", "70", "1",
            "10", "-50", "20", "-50", "10", "50", "20", "-50", "10", "50", "20", "50", "10", "-50", "20", "50",
            # Tilted normal (0.6, 0, 0.8), elev=1, thick=2 -> Z in [0.8, 4.8], max X=1.8
            "0", "LWPOLYLINE", "8", "OBSTACLES", "70", "1", "38", "1", "39", "2",
            "210", "0.6", "220", "0", "230", "0.8",
            "10", "0", "20", "0", "10", "4", "20", "0", "10", "4", "20", "4", "10", "0", "20", "4",
            # Horizontal normal (0.6, 0.8, 0), elev=0, thick=2 -> non-empty mesh, max X=1.2, Y=4.0, Z in [0, 4]
            "0", "LWPOLYLINE", "8", "OBSTACLES", "70", "1", "38", "0", "39", "2",
            "210", "0.6", "220", "0.8", "230", "0",
            "10", "0", "20", "0", "10", "4", "20", "0", "10", "4", "20", "4", "10", "0", "20", "4",
            # Two semicircular ARCs at (20,20,0), r=2, thick=-2, normal (0,0,-1) -> stitched Z in [0, 2]
            "0", "ARC", "8", "OBSTACLES", "10", "20", "20", "20", "30", "0", "39", "-2", "40", "2", "50", "0", "51", "180",
            "210", "0", "220", "0", "230", "-1",
            "0", "ARC", "8", "OBSTACLES", "10", "20", "20", "20", "30", "0", "39", "-2", "40", "2", "50", "180", "51", "360",
            "210", "0", "220", "0", "230", "-1",
            "0", "ENDSEC", "0", "EOF",
        ]) + "\n"
        (self.ws / "UserData" / "TiltedStitched.dxf").write_text(dxf_r8, encoding="utf-8")
        r8_parsed = parse_ascii_dxf(self.ws, "TiltedStitched.dxf")
        self.assertEqual(len(r8_parsed["obstacles"]), 3)
        o_tilt, o_horiz, o_arc = r8_parsed["obstacles"]
        self.assertAlmostEqual(min(v[2] for v in o_tilt["vertices"]), 0.8, places=5)
        self.assertAlmostEqual(max(v[2] for v in o_tilt["vertices"]), 4.8, places=5)
        self.assertAlmostEqual(max(v[0] for v in o_tilt["vertices"]), 1.8, places=5)
        self.assertAlmostEqual(max(v[0] for v in o_horiz["vertices"]), 1.2, places=5)
        self.assertAlmostEqual(max(v[1] for v in o_horiz["vertices"]), 4.0, places=5)
        self.assertAlmostEqual(min(v[2] for v in o_horiz["vertices"]), 0.0, places=5)
        self.assertAlmostEqual(max(v[2] for v in o_horiz["vertices"]), 4.0, places=5)
        self.assertAlmostEqual(min(v[2] for v in o_arc["vertices"]), 0.0, places=5)
        self.assertAlmostEqual(max(v[2] for v in o_arc["vertices"]), 2.0, places=5)

    def test_resolve_report_layout_preserves_vcx_and_validates_strictly(self) -> None:
        vc_txt = "\n".join([
            "PVObject_=pvVCalcul",
            "  Comment=With3D",
            "  PVObject_Ombrage=pvShading",
            "    Flags=$000A0100",
            "    ListeObjets, list of=2",
            "      PVObject_1=pvShdGround",
            "        Comment=SiteDEM",
            "        DOrigine=0.000,0.000,0.000",
            "        NPts=3",
            "        Point_1=0.000,0.000,1.000",
            "        Point_2=10.000,0.000,1.000",
            "        Point_3=10.000,10.000,2.000",
            "        NFaces=1",
            "        Faces=0,1,2,-1",
            "      End of PVObject pvShdGround",
            "      PVObject_2=pvShdElemObject",
            "        Comment=OakTree",
            "        DOrigine=20.000,20.000,0.000",
            "        ObjetElemType=oeTree",
            "        Params=6.000,4.000,2.000,1.500,4.000,0.400,",
            "      End of PVObject pvShdElemObject",
            "    End of ListeObjets",
            "  End of PVObject pvShading",
            "End of PVObject pvVCalcul",
        ]) + "\n"
        (self.ws / "Projects" / "Overlay.PRJ").write_text("PVObject_=pvProject\nEnd of PVObject pvProject\n", encoding="utf-8")
        (self.ws / "Projects" / "Overlay.VC0").write_text(vc_txt, encoding="utf-8")

        merged, _, _ = resolve_report_layout(
            primary_scenario={"label": "Base", "project": "Overlay.PRJ", "variant": "VC0"},
            all_scenarios=[{"label": "Base"}],
            top_layout_preview={"site_polygon": [[0, 0], [30, 0], [30, 30], [0, 30]], "exclusion_zones": [], "obstacles": [], "terrain_points": []},
            top_include_3d=False,
            store=self.store,
            workspace=self.ws,
        )
        self.assertIsNotNone(merged["terrain_mesh"])
        self.assertEqual(len(merged["obstacles"]), 1)
        self.assertEqual(len(merged["site_polygon"]), 4)

        for bad_lp in (
            {"obstacles": [{"kind": "tree", "name": "T1"}]},
            {"obstacles": [{"kind": "tree", "name": "TreeMesh", "vertices": [[0, 0, 0], [1, 0, 0], [0, 1, 2]]}]},
            {"obstacles": [{"kind": "tree", "name": "TreeMidMesh", "middle_height_m": 2.0, "vertices": [[0, 0, 0], [1, 0, 0], [0, 1, 2]], "triangles": [[0, 1, 2]]}]},
            {"obstacles": [{"name": "Mesh2D", "vertices": [[0, 0], [1, 0], [1, 1]]}]},
            {"tables": [{"origin_m": ["bad"]}]},
            {"tables": [{"origin_m": [0, 0, 0], "orientation_id": 0}]},
        ):
            with self.subTest(bad_lp=bad_lp):
                with self.assertRaises(ValueError):
                    resolve_report_layout(
                        primary_scenario={"label": "Bad"},
                        all_scenarios=[{"label": "Bad"}],
                        top_layout_preview=bad_lp,
                        top_include_3d=False,
                        store=None,
                        workspace=self.ws,
                    )

        # orientation_id=None normalizes cleanly through figure building without TypeError
        norm_layout, _, _ = resolve_report_layout(
            primary_scenario={"label": "NullOid"},
            all_scenarios=[{"label": "NullOid"}],
            top_layout_preview={"tables": [{"origin_m": [5, 5, 0], "long_shed_m": 4, "larg_shed_m": 2, "orientation_id": None}]},
            top_include_3d=True,
            store=None,
            workspace=self.ws,
        )
        fig2d, fig3d = build_layout_figures(norm_layout, include_3d=True, language="en", palette=["#2563eb", "#0d9488"])
        self.assertIsNotNone(fig2d)
        self.assertIsNotNone(fig3d)


if __name__ == "__main__":
    unittest.main()
