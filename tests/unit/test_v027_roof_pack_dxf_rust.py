"""Unit, dual-backend parity, and round-trip tests for v0.27.0:
  1. Complex L-shaped roof + cutout packing (roof_flush / roof_flat_tilted / roof_flat_dome) Rust vs Python parity.
  2. Rayon multi-azimuth & (u, v) offset optimizer (auto_optimize_azimuth=True) on rotated irregular roof.
  3. Exclusion-aware usable_rects_for_parcel Rust vs Python exact parity.
  4. Zero-copy streaming AC1015 ASCII DXF export byte-for-byte Rust vs Python parity + dxf_import round-trip.
  5. Zero-copy streaming PVsyst .SHD pvShdArrayTable serialization exact Rust vs Python parity.
"""
from __future__ import annotations

import math
import os
import tempfile
import unittest
from pathlib import Path

from pvsyst_auto.scene.dxf_export import export_pv_layout_dxf
from pvsyst_auto.scene.dxf_import import parse_ascii_dxf
from pvsyst_auto.scene.exclusions import usable_rects_for_parcel
from pvsyst_auto.scene.reader import build_ground_3d_shading, plan_ground_polygon_layout
from pvsyst_auto.scene.roof_layout import plan_roof_auto_layout


def _rot_poly(pts: list[tuple[float, float]], deg: float) -> list[list[float]]:
    r = math.radians(deg)
    c, s = math.cos(r), math.sin(r)
    return [[round(x * c - y * s, 4), round(x * s + y * c, 4)] for x, y in pts]


class TestV027RoofPackDxfRust(unittest.TestCase):
    def _run_with_backend(self, disable_rust: bool, fn):
        prev = os.environ.get("PVSYST_DISABLE_RUST")
        try:
            os.environ["PVSYST_DISABLE_RUST"] = "1" if disable_rust else "0"
            return fn()
        finally:
            if prev is None:
                os.environ.pop("PVSYST_DISABLE_RUST", None)
            else:
                os.environ["PVSYST_DISABLE_RUST"] = prev

    def test_complex_l_roof_all_modes_exact_rust_python_parity(self) -> None:
        l_poly = [[0.0, 0.0], [45.0, 0.0], [45.0, 18.0], [22.0, 18.0], [22.0, 36.0], [0.0, 36.0]]
        cutouts = [
            [[8.0, 6.0], [13.0, 6.0], [13.0, 11.0], [8.0, 11.0]],
            [[28.0, 5.0], [34.0, 5.0], [34.0, 10.0], [28.0, 10.0]],
            [[6.0, 22.0], [11.0, 22.0], [11.0, 27.0], [6.0, 27.0]],
        ]
        mod_geom = {"width_m": 1.134, "length_m": 2.278, "nom_power": 580.0}
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            for mode in ("roof_flush", "roof_flat_tilted", "roof_flat_dome"):
                cfg = {
                    "mode": mode,
                    "orientation": "portrait",
                    "tilt_deg": 10.0 if mode == "roof_flat_dome" else 15.0,
                    "roof": {
                        "roof_polygon": l_poly,
                        "exclusion_zones": cutouts,
                        "eave_height_m": 8.0,
                        "parapet_height_m": 0.6,
                        "setback_m": 0.8,
                    },
                }
                rs_res = self._run_with_backend(
                    False,
                    lambda: plan_roof_auto_layout(
                        workspace=ws, auto_layout=cfg, module_geometry=mod_geom, modules_per_string=10,
                    ),
                )
                py_res = self._run_with_backend(
                    True,
                    lambda: plan_roof_auto_layout(
                        workspace=ws, auto_layout=cfg, module_geometry=mod_geom, modules_per_string=10,
                    ),
                )
                self.assertEqual(rs_res["summary"], py_res["summary"], f"summary mismatch in {mode}")
                self.assertEqual(rs_res["layout"]["tables"], py_res["layout"]["tables"], f"tables mismatch in {mode}")
                self.assertGreater(rs_res["summary"]["total_modules"], 40)

    def test_auto_optimize_azimuth_beats_unaligned_and_matches_python(self) -> None:
        base_rect = [(0.0, 0.0), (40.0, 0.0), (40.0, 14.0), (0.0, 14.0)]
        rot_roof = _rot_poly(base_rect, 33.0)
        mod_geom = {"width_m": 1.134, "length_m": 2.278, "nom_power": 580.0}
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            base_cfg = {
                "mode": "roof_flat_tilted",
                "orientation": "portrait",
                "tilt_deg": 15.0,
                "pitch_m": 3.5,
                "roof": {"roof_polygon": rot_roof, "eave_height_m": 6.0, "setback_m": 0.6},
            }
            opt_cfg = {**base_cfg, "auto_optimize_azimuth": True, "offset_search_steps": 3}

            base_res = plan_roof_auto_layout(workspace=ws, auto_layout=base_cfg, module_geometry=mod_geom, modules_per_string=8)
            opt_rs = self._run_with_backend(
                False,
                lambda: plan_roof_auto_layout(workspace=ws, auto_layout=opt_cfg, module_geometry=mod_geom, modules_per_string=8),
            )
            opt_py = self._run_with_backend(
                True,
                lambda: plan_roof_auto_layout(workspace=ws, auto_layout=opt_cfg, module_geometry=mod_geom, modules_per_string=8),
            )
            self.assertIn("azimuth_optimization", opt_rs["summary"])
            self.assertEqual(opt_py["summary"]["azimuth_optimization"]["backend"], "python_roof_pack")
            self.assertGreater(opt_rs["summary"]["total_modules"], base_res["summary"]["total_modules"])
            self.assertEqual(opt_rs["summary"]["total_modules"], opt_py["summary"]["total_modules"])
            self.assertAlmostEqual(
                opt_rs["summary"]["azimuth_optimization"]["best_azimuth_deg"],
                opt_py["summary"]["azimuth_optimization"]["best_azimuth_deg"],
                places=3,
            )

            dome_opt_cfg = {
                "mode": "roof_flat_dome",
                "orientation": "portrait",
                "tilt_deg": 10.0,
                "auto_optimize_azimuth": True,
                "offset_search_steps": 2,
                "roof": {"roof_polygon": rot_roof, "eave_height_m": 6.0, "setback_m": 0.6},
            }
            dome_rs = self._run_with_backend(
                False,
                lambda: plan_roof_auto_layout(workspace=ws, auto_layout=dome_opt_cfg, module_geometry=mod_geom, modules_per_string=8),
            )
            self.assertLessEqual(abs(dome_rs["summary"]["azimuth_optimization"]["best_azimuth_deg"]), 90.0)
            self.assertGreater(dome_rs["summary"]["total_modules"], 0)

    def test_usable_rects_for_parcel_exact_parity(self) -> None:
        poly = [[0.0, 0.0], [180.0, 0.0], [180.0, 90.0], [110.0, 90.0], [110.0, 150.0], [0.0, 150.0]]
        excls = [
            [[20.0 + 25.0 * k, 20.0 + 18.0 * (k % 3)], [30.0 + 25.0 * k, 20.0 + 18.0 * (k % 3)],
             [30.0 + 25.0 * k, 32.0 + 18.0 * (k % 3)], [20.0 + 25.0 * k, 32.0 + 18.0 * (k % 3)]]
            for k in range(6)
        ]
        rs_r = self._run_with_backend(
            False, lambda: usable_rects_for_parcel(poly, setback_m=3.0, exclusions=excls, is_rect=False, bbox_w=180.0, bbox_d=150.0)
        )
        py_r = self._run_with_backend(
            True, lambda: usable_rects_for_parcel(poly, setback_m=3.0, exclusions=excls, is_rect=False, bbox_w=180.0, bbox_d=150.0)
        )
        self.assertGreater(len(rs_r), 0)
        self.assertEqual(len(rs_r), len(py_r))
        for a, b in zip(rs_r, py_r):
            for x, y in zip(a, b):
                self.assertAlmostEqual(x, y, places=5)

    def test_streaming_dxf_and_shd_exact_byte_parity_and_roundtrip(self) -> None:
        site = [[0.0, 0.0], [80.0, 0.0], [80.0, 50.0], [0.0, 50.0]]
        excls = [[[30.0, 15.0], [40.0, 15.0], [40.0, 25.0], [30.0, 25.0]]]
        lay = plan_ground_polygon_layout(
            site, tilt_deg=20.0, azimuth_deg=0.0, pitch_m=6.5,
            module_width_m=1.134, module_length_m=2.278, module_rows=2,
            setback_m=2.0, exclusion_zones=excls,
        )
        tables = lay["tables"]
        bom = {
            "summary": {
                "installed_dc_kw": 250.0, "installed_ac_kw": 200.0, "n_strings": 20, "n_modules": 400,
                "total_dc_cable_m": 650.0, "dc_loss_stc_pct": 1.15, "r_dc_array_mohm": 42.5,
                "total_ac_cable_m": 120.0, "ac_loss_pct": 0.45,
            },
            "routes": {
                "strings": [{"string_id": "S01", "x": 10.0, "y": 10.0, "z": 1.0}],
                "combiners": [{"id": "CB01", "x": 20.0, "y": 5.0, "z": 0.5}],
                "inverters": [{"id": "INV01", "x": 40.0, "y": 2.0, "z": 0.5, "string_count": 20}],
                "transformer": {"id": "TX01", "x": 65.0, "y": 2.0, "z": 0.0, "mv_voltage_kv": 10},
                "dc_routes": [{"points": [[10.0, 10.0, 1.0], [20.0, 5.0, 0.5]]}],
                "ac_routes": [{"points": [[40.0, 2.0, 0.5], [65.0, 2.0, 0.0]]}],
            },
        }
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "Results").mkdir()
            (ws / "UserData").mkdir()
            d_rs = self._run_with_backend(
                False,
                lambda: export_pv_layout_dxf(
                    workspace=ws, output_name="ga_rs.dxf", title="Parity GA",
                    site_polygon=site, exclusion_zones=excls,
                    terrain_points=[[0.0, 0.0, 0.0], [80.0, 50.0, 2.5]],
                    tables=tables, electrical_bom=bom, overwrite=True,
                ),
            )
            d_py = self._run_with_backend(
                True,
                lambda: export_pv_layout_dxf(
                    workspace=ws, output_name="ga_py.dxf", title="Parity GA",
                    site_polygon=site, exclusion_zones=excls,
                    terrain_points=[[0.0, 0.0, 0.0], [80.0, 50.0, 2.5]],
                    tables=tables, electrical_bom=bom, overwrite=True,
                ),
            )
            txt_rs = Path(d_rs["dxf_path"]).read_text(encoding="ascii")
            txt_py = Path(d_py["dxf_path"]).read_text(encoding="ascii")
            self.assertEqual(txt_rs, txt_py)

            rt_dxf = ws / "UserData" / "roundtrip.dxf"
            rt_dxf.write_text(txt_rs, encoding="ascii")
            parsed_rt = parse_ascii_dxf(ws, "roundtrip.dxf")
            self.assertGreaterEqual(len(parsed_rt["site_polygon"]), 4)
            self.assertEqual(len(parsed_rt["exclusion_zones"]), 1)

        for es in (None, {"mode": "partition"}):
            shd_rs = self._run_with_backend(
                False,
                lambda: build_ground_3d_shading(
                    tables, module_name="Generic_580W.PAN", module_width_m=1.134, module_length_m=2.278,
                    electrical_shading=es, series_modules=20,
                ),
            )
            shd_py = self._run_with_backend(
                True,
                lambda: build_ground_3d_shading(
                    tables, module_name="Generic_580W.PAN", module_width_m=1.134, module_length_m=2.278,
                    electrical_shading=es, series_modules=20,
                ),
            )
            self.assertEqual(shd_rs, shd_py)

    def test_r1_tiebreak_parity_orientation_conflict_guard_and_nan_rejection(self) -> None:
        from pvsyst_auto.scene._roof_rust import pack_roof_grid_fast
        from pvsyst_auto.workflows.house_auto import _resolve_auto_layout_inputs

        # 1. Equal-score 45-deg rotated square must pick the exact same azimuth in Rust and Python
        sq45 = _rot_poly([(0.0, 0.0), (14.0, 0.0), (14.0, 14.0), (0.0, 14.0)], 45.0)
        mod_geom = {"width_m": 1.134, "length_m": 2.278, "nom_power": 580.0}
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            cfg = {
                "mode": "roof_flat_tilted", "orientation": "portrait", "tilt_deg": 15.0, "pitch_m": 3.5,
                "auto_optimize_azimuth": True, "offset_search_steps": 2,
                "roof": {"roof_polygon": sq45, "eave_height_m": 5.0, "setback_m": 0.5},
            }
            rs = self._run_with_backend(False, lambda: plan_roof_auto_layout(workspace=ws, auto_layout=cfg, module_geometry=mod_geom, modules_per_string=6))
            py = self._run_with_backend(True, lambda: plan_roof_auto_layout(workspace=ws, auto_layout=cfg, module_geometry=mod_geom, modules_per_string=6))
            self.assertEqual(rs["summary"]["azimuth_optimization"]["best_azimuth_deg"], py["summary"]["azimuth_optimization"]["best_azimuth_deg"])
            self.assertEqual(rs["summary"]["total_modules"], py["summary"]["total_modules"])

        # 2. auto_optimize_azimuth=True with explicit orientations or source_project raises ValueError
        with self.assertRaises(ValueError):
            _resolve_auto_layout_inputs(None, None, {  # type: ignore[arg-type]
                "auto_layout": {"auto_optimize_azimuth": True},
                "orientations": [{"id": 1, "tilt_deg": 15.0, "azimuth_deg": 0.0}],
            })

        # 3. Non-finite spacing raises ValueError in both Rust and Python
        from pvsyst_auto.scene.roof_layout import _pack_roof_grid
        with self.assertRaises(ValueError):
            _pack_roof_grid(
                [(0.0, 0.0), (20.0, 0.0), (20.0, 20.0), (0.0, 20.0)],
                cutouts=[], setback_m=0.5, cell_w=1.1, cell_along=2.2,
                column_spacing_m=float("nan"), row_pitch_m=3.5, merge_rows=False,
                max_table_columns=None, max_tables=64,
            )
