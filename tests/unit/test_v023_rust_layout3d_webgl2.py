"""Dual-backend Rust vs pure-Python parity tests & 10,000-table WebGL2 GPU preview tests for v0.23.0."""
from __future__ import annotations

import math
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pvsyst_auto._accel as accel
from pvsyst_auto.engineering.electrical_bom import compute_electrical_bom_and_routing
from pvsyst_auto.scene.reader import plan_ground_polygon_layout
from pvsyst_auto.scene.terrain import build_terrain_mesh
from pvsyst_auto.scene.tracker_layout import (
    analyze_tracker_terrain_following,
    drape_tracker_tables_on_terrain,
    plan_tracker_polygon_layout,
)
from pvsyst_auto.workflows.preview_html import generate_interactive_preview_html


def _with_backend(enable_rust: bool):
    """Context manager toggling PVSYST_DISABLE_RUST cleanly."""
    val = "0" if enable_rust else "1"
    return patch.dict(os.environ, {"PVSYST_DISABLE_RUST": val})


class TestV023RustLayout3DAndWebGL2(unittest.TestCase):
    def _sample_site_and_terrain(self):
        # Non-convex L-shaped 180m x 160m site with 3 exclusion zones
        site = [
            [0.0, 0.0], [180.0, 0.0], [180.0, 90.0],
            [110.0, 90.0], [110.0, 160.0], [0.0, 160.0],
        ]
        exclusions = [
            [[35.0, 25.0], [55.0, 25.0], [55.0, 45.0], [35.0, 45.0]],
            [[125.0, 30.0], [150.0, 30.0], [150.0, 55.0], [125.0, 55.0]],
            [[25.0, 105.0], [50.0, 105.0], [50.0, 125.0], [25.0, 125.0]],
        ]
        pts = [
            [
                float(x), float(y),
                round(0.08 * x + 2.8 * math.sin(y / 35.0) + 1.5 * math.cos(x / 50.0), 3),
            ]
            for x in range(-20, 201, 20)
            for y in range(-20, 181, 20)
        ]
        return site, exclusions, pts

    def test_ground_polygon_layout_rust_python_parity(self) -> None:
        site, exclusions, _ = self._sample_site_and_terrain()
        kwargs = dict(
            tilt_deg=22.0, azimuth_deg=15.0, pitch_m=8.5,
            module_width_m=1.134, module_length_m=2.278,
            module_rows=2, module_orientation="portrait",
            spacing_x_m=0.02, spacing_y_m=0.02, setback_m=2.5,
            ground_clearance_m=0.8, max_table_columns=28,
            base_slope_deg=4.5, exclusion_zones=exclusions,
        )
        with _with_backend(True):
            res_rs = plan_ground_polygon_layout(site, **kwargs)
        with _with_backend(False):
            res_py = plan_ground_polygon_layout(site, **kwargs)

        self.assertEqual(res_rs["table_count"], res_py["table_count"])
        self.assertEqual(res_rs["row_count"], res_py["row_count"])
        self.assertEqual(res_rs["total_modules"], res_py["total_modules"])
        self.assertAlmostEqual(res_rs["collector_area_m2"], res_py["collector_area_m2"], places=5)
        for tr, tp in zip(res_rs["tables"], res_py["tables"]):
            self.assertEqual(tr["name"], tp["name"])
            self.assertEqual(tr["module_columns"], tp["module_columns"])
            self.assertAlmostEqual(tr["long_shed_m"], tp["long_shed_m"], places=6)
            for a, b in zip(tr["origin_m"], tp["origin_m"]):
                self.assertAlmostEqual(a, b, places=5)

    def test_tracker_layout_draping_and_audit_rust_python_parity(self) -> None:
        site, exclusions, pts = self._sample_site_and_terrain()
        tkw = dict(
            axis_azimuth_deg=8.0, pitch_ew_m=6.5,
            module_width_m=1.134, module_length_m=2.278,
            module_rows=1, module_orientation="portrait",
            spacing_x_m=0.02, spacing_y_m=0.02, setback_m=2.0,
            ground_clearance_m=1.5, max_table_columns=56,
            n_mod_serie=28, exclusion_zones=exclusions,
        )
        with _with_backend(True):
            lay_rs = plan_tracker_polygon_layout(site, **tkw)
            mesh_rs = build_terrain_mesh({"points": pts})
            draped1_rs = drape_tracker_tables_on_terrain(
                lay_rs["tables"], mesh_rs, ground_clearance_m=1.5, follow_slope=True,
                max_axis_tilt_deg=12.0, articulated_segments=1, avoid_exceeding_slope=True,
            )
            draped3_rs = drape_tracker_tables_on_terrain(
                lay_rs["tables"], mesh_rs, ground_clearance_m=1.5, follow_slope=True,
                max_axis_tilt_deg=12.0, articulated_segments=3, max_joint_angle_deg=2.5,
                avoid_exceeding_slope=False,
            )
            audit_rs = analyze_tracker_terrain_following(lay_rs["tables"], mesh_rs, pitch_m=6.5, max_axis_tilt_deg=12.0)

        with _with_backend(False):
            lay_py = plan_tracker_polygon_layout(site, **tkw)
            mesh_py = build_terrain_mesh({"points": pts})
            draped1_py = drape_tracker_tables_on_terrain(
                lay_py["tables"], mesh_py, ground_clearance_m=1.5, follow_slope=True,
                max_axis_tilt_deg=12.0, articulated_segments=1, avoid_exceeding_slope=True,
            )
            draped3_py = drape_tracker_tables_on_terrain(
                lay_py["tables"], mesh_py, ground_clearance_m=1.5, follow_slope=True,
                max_axis_tilt_deg=12.0, articulated_segments=3, max_joint_angle_deg=2.5,
                avoid_exceeding_slope=False,
            )
            audit_py = analyze_tracker_terrain_following(lay_py["tables"], mesh_py, pitch_m=6.5, max_axis_tilt_deg=12.0)

        self.assertEqual(lay_rs["tracker_count"], lay_py["tracker_count"])
        self.assertEqual(lay_rs["total_modules"], lay_py["total_modules"])
        self.assertEqual(len(draped1_rs), len(draped1_py))
        self.assertEqual(len(draped3_rs), len(draped3_py))
        self.assertEqual(audit_rs, audit_py)

        for sr, sp in zip(draped3_rs, draped3_py):
            self.assertEqual(sr["name"], sp["name"])
            self.assertEqual(sr["module_columns"], sp["module_columns"])
            self.assertEqual(sr["module_count"], sp["module_count"])
            self.assertEqual(sr["ground_collision"], sp["ground_collision"])
            self.assertEqual(sr["slope_exceeded"], sp["slope_exceeded"])
            self.assertAlmostEqual(sr["axis_tilt_deg"], sp["axis_tilt_deg"], places=3)
            self.assertAlmostEqual(sr["min_clearance_m"], sp["min_clearance_m"], places=3)
            for a, b in zip(sr["origin_m"], sp["origin_m"]):
                self.assertAlmostEqual(a, b, places=4)

    def test_electrical_bom_3d_routing_rust_python_parity(self) -> None:
        site, exclusions, pts = self._sample_site_and_terrain()
        with _with_backend(True):
            lay = plan_tracker_polygon_layout(
                site, axis_azimuth_deg=0.0, pitch_ew_m=6.5,
                module_width_m=1.134, module_length_m=2.278,
                module_rows=1, setback_m=2.0, max_table_columns=56,
                n_mod_serie=28, exclusion_zones=exclusions,
            )
            mesh_rs = build_terrain_mesh({"points": pts})
            elec = {
                "n_inverters": 6,
                "n_strings_total": lay["total_strings"],
                "modules_per_string": 28,
                "vmp_stc": 44.12,
                "imp_stc": 13.60,
                "inverter_ac_kw": 250.0,
                "inverter_v_ac": 800.0,
            }
            bom_rs = compute_electrical_bom_and_routing(
                electrical=elec, tables=lay["tables"], terrain=mesh_rs,
                options={"use_combiners": True, "strings_per_combiner": 12},
            )
        with _with_backend(False):
            mesh_py = build_terrain_mesh({"points": pts})
            bom_py = compute_electrical_bom_and_routing(
                electrical=elec, tables=lay["tables"], terrain=mesh_py,
                options={"use_combiners": True, "strings_per_combiner": 12},
            )

        self.assertEqual(len(bom_rs["routes"]["dc_routes"]), len(bom_py["routes"]["dc_routes"]))
        self.assertEqual(len(bom_rs["routes"]["ac_routes"]), len(bom_py["routes"]["ac_routes"]))
        self.assertAlmostEqual(
            bom_rs["summary"]["r_dc_array_mohm"],
            bom_py["summary"]["r_dc_array_mohm"],
            places=4,
        )
        self.assertAlmostEqual(
            bom_rs["summary"]["total_dc_cable_m"],
            bom_py["summary"]["total_dc_cable_m"],
            places=2,
        )
        self.assertAlmostEqual(
            bom_rs["summary"]["total_ac_cable_m"],
            bom_py["summary"]["total_ac_cable_m"],
            places=2,
        )

    def test_webgl2_gpu_preview_10000_tables_zero_cdn_and_canvas2d_fallback(self) -> None:
        # 10,000 PV tables (100 x 100 grid) + DEM + exclusions -> zero-CDN WebGL2 HTML
        tables = [
            {
                "origin_m": [float(c * 7.0), float(r * 12.0), 1.5 + 0.01 * c],
                "long_shed_m": 2.28,
                "larg_shed_m": 10.0,
                "axis_azimuth_deg": 0.0,
                "axis_tilt_deg": 0.5,
            }
            for r in range(100)
            for c in range(100)
        ]
        terrain_pts = [[float(x), float(y), 0.01 * x] for x in (0, 350, 700) for y in (0, 600, 1200)]
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "Results").mkdir()
            res = generate_interactive_preview_html(
                workspace=ws,
                output_name="utility_10k_webgl2.html",
                title="100 MW WebGL2 GPU Stress Test",
                scene={
                    "site_polygon": [[0, 0], [720, 0], [720, 1220], [0, 1220]],
                    "exclusion_zones": [[[200, 200], [260, 200], [260, 260], [200, 260]]],
                    "terrain_points": terrain_pts,
                    "tables": tables,
                },
                overwrite=True,
            )
            self.assertEqual(res["table_count"], 10000)
            html_txt = Path(res["preview_html_path"]).read_text(encoding="utf-8")
            # Zero external CDN references
            self.assertNotIn("https://", html_txt)
            self.assertNotIn("http://", html_txt)
            # Both WebGL2 instanced GPU renderer and Canvas 2D fallback present + MCP App markers
            self.assertIn("id=\"view3d\"", html_txt)
            self.assertIn("id=\"view3dGl\"", html_txt)
            self.assertIn("id=\"selEngine\"", html_txt)
            self.assertIn("createWebGL2Renderer", html_txt)
            self.assertIn("drawArraysInstanced", html_txt)
            self.assertIn("Renderer: WebGL2 GPU", html_txt)
            self.assertIn("Renderer: Canvas 2D", html_txt)
            self.assertIn("ui/initialize", html_txt)
            self.assertIn("obsTopQuads", html_txt)
            self.assertIn("polyTblMesh", html_txt)

    def test_codex_r1_safety_partial_dem_and_non_quad_webgl2(self) -> None:
        rs = accel.get_rust_core()
        mesh = build_terrain_mesh({"points": [[0, 0, 0], [100, 0, 5], [100, 100, 10], [0, 100, 5]]})
        # 1. NaN azimuth MUST raise ValueError in both Rust and pure Python (never failing open)
        bad_tbl = [{"name": "T_NAN", "origin_m": [30.0, 30.0, 0.0], "long_shed_m": 2.2, "larg_shed_m": 20.0, "axis_azimuth_deg": float("nan"), "axis_tilt_deg": 0.0, "module_rows": 1, "module_columns": 20, "module_count": 20}]
        with self.assertRaises(ValueError):
            drape_tracker_tables_on_terrain(bad_tbl, mesh, articulated_segments=2)
        with self.assertRaises(ValueError):
            analyze_tracker_terrain_following(bad_tbl, mesh, pitch_m=6.0)
        # 2. Zero col_quantum or zero pitch MUST raise ValueError (never PanicException or unbounded loop)
        if rs is not None:
            poly = [(0.0, 0.0), (50.0, 0.0), (50.0, 50.0), (0.0, 50.0)]
            with self.assertRaises(ValueError):
                rs.plan_tracker_polygon_layout_rs(poly, [], 0.0, 6.0, 1.1, 0.02, 0.0, 2.2, 0, None)
            with self.assertRaises(ValueError):
                rs.plan_ground_polygon_layout_rs(poly, [], 0.0, 0.0, 1.1, 0.02, 0.0, 2.0, 0.0, 1.0, None)
        # 3. Partial-coverage DEM fallback uses table-center sampled ground Z (not raw stored Z=100)
        class _PartialTerrain:
            def sample(self, x: float, y: float):
                return (5.0, (0.0, 0.0, 1.0)) if abs(x - 20.0) < 0.5 else (float("nan"), (0.0, 0.0, 1.0))
        bom = compute_electrical_bom_and_routing(
            electrical={"n_inverters": 1, "n_strings_total": 4, "modules_per_string": 20, "vmp_stc": 41.0, "imp_stc": 13.0, "inverter_ac_kw": 50.0},
            tables=[{"x": 20.0, "y": 20.0, "z": 100.0, "width_m": 16.0, "length_m": 4.0, "azimuth_deg": 0.0}],
            terrain=_PartialTerrain(),
        )
        # Every string anchor fell back to table-center ground z=5.0, not stored z=100.0!
        self.assertTrue(all(abs(s["z"] - 5.0) < 1e-3 for s in bom["routes"]["strings"]))
        # 4. WebGL2 preview handles 3-vertex triangle & 5-vertex pentagon footprints + obstacles without dropping
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "Results").mkdir()
            prev = generate_interactive_preview_html(
                workspace=ws, output_name="nonquad.html", title="Non-Quad WebGL2",
                scene={
                    "site_polygon": [[0, 0], [80, 0], [80, 80], [0, 80]],
                    "tables": [
                        {"polygon": [[10, 10], [20, 10], [15, 20]], "z": 2.0},
                        {"polygon": [[30, 10], [40, 10], [45, 18], [35, 25], [28, 18]], "z": 2.0},
                    ],
                    "obstacles": [{"x": 50, "y": 50, "w": 6, "d": 6, "h": 8, "z": 0}],
                },
                overwrite=True,
            )
            self.assertEqual(prev["table_count"], 2)


if __name__ == "__main__":
    unittest.main()
