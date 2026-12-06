"""Dual-backend Rust vs pure-Python parity & end-to-end delivery wiring tests for v0.40.0:
ASCE 7-22 Structural Wind Zoning + Broms Geotechnical Pile Foundation + Real Producer DXF/Excel Wiring.
"""
from __future__ import annotations

import math
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import openpyxl

from pvsyst_auto._accel import get_rust_core
import pvsyst_auto.engineering as eng_pkg
import pvsyst_auto.scene as scene_pkg
import pvsyst_auto.weather as weather_pkg
import pvsyst_auto.workflows as wf_pkg
from pvsyst_auto.scene._geotech_wind import audit_wind_foundation_geotech
from pvsyst_auto.scene.dxf_export import export_pv_layout_dxf
from pvsyst_auto.workflows._delivery_hooks import inject_preconstruction_sheets_into_xlsx


class TestV040GeotechWindAndDeliveryWiring(unittest.TestCase):
    def test_geotech_wind_audit_parity_and_physics(self) -> None:
        tables = [
            {"x": float(r * 14.0), "y": float(c * 8.0), "width_m": 12.0, "length_m": 4.2, "tilt_deg": 25.0, "hub_height_m": 1.8, "n_piles": 4}
            for r in range(10)
            for c in range(10)
        ]

        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "0"}):
            rs_mod = get_rust_core()
            if rs_mod is not None:
                self.assertTrue(hasattr(rs_mod, "audit_wind_foundation_geotech_rs"))
            g_rs = audit_wind_foundation_geotech(
                tables=tables, v_design_ms=45.0, ground_snow_kn_m2=0.8,
                exposure_category="C", soil_class="medium_sand",
            )
            g_soft = audit_wind_foundation_geotech(
                tables=tables, v_design_ms=45.0, ground_snow_kn_m2=0.8,
                exposure_category="C", soil_class="soft_clay",
            )
            g_rock = audit_wind_foundation_geotech(
                tables=tables, v_design_ms=45.0, ground_snow_kn_m2=0.8,
                exposure_category="C", soil_class="weathered_rock",
            )
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            g_py = audit_wind_foundation_geotech(
                tables=tables, v_design_ms=45.0, ground_snow_kn_m2=0.8,
                exposure_category="C", soil_class="medium_sand",
            )

        self.assertEqual(g_rs["zone_counts"], g_py["zone_counts"])
        self.assertEqual(g_rs["max_pile_uplift_kn"], g_py["max_pile_uplift_kn"])
        self.assertEqual(g_rs["max_embed_depth_m"], g_py["max_embed_depth_m"])
        self.assertEqual(g_rs["total_foundation_steel_tonnes"], g_py["total_foundation_steel_tonnes"])
        self.assertEqual(g_rs["tables"], g_py["tables"])

        self.assertGreater(g_rs["zone_counts"]["interior"], 0)
        self.assertGreater(g_rs["zone_counts"]["perimeter"], 0)
        self.assertGreater(g_rs["zone_counts"]["corner"], 0)
        by_zone = {z: [t["pile_uplift_kn"] for t in g_rs["tables"] if t["wind_zone"] == z][0] for z in ("interior", "perimeter", "corner")}
        self.assertGreater(by_zone["corner"], by_zone["perimeter"])
        self.assertGreater(by_zone["perimeter"], by_zone["interior"])
        self.assertGreater(g_soft["max_embed_depth_m"], g_rock["max_embed_depth_m"])

    def test_r1_geotech_asce7_22_and_broms_regressions(self) -> None:
        for dis in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": dis}):
                # P2 #8: ASCE 7-22 q_z at Exposure C, V=42 m/s, K_zt=K_e=1 is ~0.919 kPa (not 0.781)
                g_qz = audit_wind_foundation_geotech(
                    tables=[{"x": 0.0, "y": 0.0, "width_m": 4.0, "length_m": 2.0, "hub_height_m": 1.8}],
                    v_design_ms=42.0, exposure_category="C", k_zt=1.0, k_e=1.0,
                )
                self.assertAlmostEqual(g_qz["tables"][0]["q_z_kpa"], 0.919, places=2)

                # P1 #4: Native tracker fields `tracker_width_m` and `axis_length_m` must match explicit width/length
                raw_trk = {"origin_m": [0.0, 0.0, 0.0], "tracker_width_m": 4.4, "axis_length_m": 60.0, "axis_azimuth_deg": 0.0, "stow_tilt_deg": 10.0, "n_piles": 6}
                exp_trk = {**raw_trk, "width_m": 4.4, "length_m": 60.0}
                a_raw = audit_wind_foundation_geotech(tables=[raw_trk], is_tracker=True)
                a_exp = audit_wind_foundation_geotech(tables=[exp_trk], is_tracker=True)
                self.assertEqual(a_raw["max_pile_uplift_kn"], a_exp["max_pile_uplift_kn"])
                self.assertGreater(a_raw["max_pile_uplift_kn"], 30.0)

                # P1 #2 & #3: Extreme typhoon sand pile must NOT clamp at 12.0 m AND must flag steel bending overstress
                g_ext = audit_wind_foundation_geotech(
                    tables=[{**raw_trk, "n_piles": 1}], v_design_ms=85.0, soil_class="medium_sand", is_tracker=True, pile_yield_moment_knm=35.0,
                )
                self.assertGreater(g_ext["max_embed_depth_m"], 12.0)
                self.assertGreater(g_ext["bending_overstressed_count"], 0)

                # P1 #5: Tracker without validated_tracker_v_crit_ms must NOT falsely pass; with validated speed it can pass
                self.assertEqual(a_raw["aeroelastic_check_basis"], "unverified_requires_wind_tunnel_v_crit")
                self.assertEqual(a_raw["aeroelastic_unstable_count"], 1)
                a_val = audit_wind_foundation_geotech(tables=[raw_trk], v_design_ms=42.0, is_tracker=True, validated_tracker_v_crit_ms=55.0)
                self.assertEqual(a_val["aeroelastic_check_basis"], "validated_v_crit")
                self.assertEqual(a_val["aeroelastic_unstable_count"], 0)

    def test_end_to_end_real_producer_dxf_excel_and_package_wiring(self) -> None:
        # Verify all v0.30-v0.40 Rust engines are exported cleanly from canonical packages
        for pkg, attr in (
            (scene_pkg, "audit_site_layout_clashes"),
            (scene_pkg, "analyze_dem_hydrology"),
            (scene_pkg, "audit_wind_foundation_geotech"),
            (scene_pkg, "batch_rect_overlaps_polygons"),
            (eng_pkg, "simulate_mv_loadflow_and_short_circuit"),
            (eng_pkg, "simulate_transformer_thermal_ageing"),
            (eng_pkg, "diagnose_scada_iec61724"),
            (weather_pkg, "synthesize_bankable_tmy"),
            (wf_pkg, "optimize_predesign_pareto"),
            (wf_pkg, "compute_shading_factor_table"),
            (wf_pkg, "compute_bifacial_view_factor_3d"),
            (wf_pkg, "simulate_string_electrical_mismatch"),
            (wf_pkg, "inject_preconstruction_sheets_into_xlsx"),
        ):
            self.assertTrue(hasattr(pkg, attr), f"Missing package export {pkg.__name__}.{attr}")

        # P1 #6 & #7 regression: feed REAL producer outputs (not hand-crafted flat dicts!) into DXF & Excel
        nx = ny = 30
        z = [20.0 + 0.15 * y + 0.25 * abs(x - 15) - (1.2 if math.hypot(x - 15, y - 20) <= 2.2 else 0.0) for y in range(ny) for x in range(nx)]
        hydro = scene_pkg.analyze_dem_hydrology(
            z_grid=z, nx=nx, ny=ny, cell_size_m=10.0,
            asset_points=[((155.0, 205.0), 101), ((155.0, 25.0), 102)],
        )
        ga = scene_pkg.audit_site_layout_clashes(
            table_quads=[((0.0, 0.0), (4.0, 0.0), (4.0, 2.0), (0.0, 2.0), 101), ((2.0, 0.0), (6.0, 0.0), (6.0, 2.0), (2.0, 2.0), 102)],
        )
        mv = eng_pkg.simulate_mv_loadflow_and_short_circuit(
            edges=[(0, 1, 0.1, 0.1, 0.0, 300.0)], bus_rated_kw=[0.0, 5000.0], hourly_pu_p=[1.0],
        )
        tables = [
            {"id": 101, "x": 155.0, "y": 205.0, "z": 0.0, "width_m": 12.0, "length_m": 4.2, "tilt_deg": 25.0, "azimuth_deg": 0.0, "n_piles": 4},
            {"id": 102, "x": 155.0, "y": 25.0, "z": 0.0, "width_m": 12.0, "length_m": 4.2, "tilt_deg": 25.0, "azimuth_deg": 0.0, "n_piles": 4},
        ]
        geotech = audit_wind_foundation_geotech(tables=tables, v_design_ms=42.0)

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "Results").mkdir()
            dxf_meta = export_pv_layout_dxf(
                workspace=ws, output_name="ga_v040_real.dxf", tables=tables,
                hydrology=hydro, clash_audit=ga, geotech_wind=geotech, overwrite=True,
            )
            self.assertGreater(dxf_meta["entity_counts"]["drainage_gullies"], 0)
            self.assertEqual(dxf_meta["entity_counts"]["clashes"], ga["total_clashes"])
            self.assertGreater(dxf_meta["entity_counts"]["wind_zone_markers"], 0)
            dxf_txt = Path(dxf_meta["dxf_path"]).read_text(encoding="ascii")
            self.assertIn("FLOOD:HIGH", dxf_txt)

            xlsx_path = ws / "Results" / "preconstruction_real.xlsx"
            inj = inject_preconstruction_sheets_into_xlsx(
                xlsx_path, mv_powerflow=mv, hydrology=hydro, clash_audit=ga, geotech_wind=geotech,
            )
            self.assertEqual(inj["sheet_count"], 2)
            wb = openpyxl.load_workbook(xlsx_path)
            mv_rows = list(wb["MV_PowerFlow_SC"].iter_rows(values_only=True))
            civ_rows = list(wb["Civil_Hydro_Geotech"].iter_rows(values_only=True))
            wb.close()
            mv_dict = {r[0]: r[1] for r in mv_rows if r and r[0]}
            civ_dict = {(r[0], r[1]): r[2] for r in civ_rows if r and r[0]}
            self.assertGreater(float(mv_dict["Recommended Switchgear Icu"]), 0.0)
            self.assertGreater(float(mv_dict["Max 3-Phase Ik3''"]), 0.0)
            self.assertEqual(int(civ_dict[("GA Clash Audit", "Total Clashes")]), ga["total_clashes"])
            self.assertEqual(int(civ_dict[("DEM Hydrology", "High-Risk Assets")]), hydro["high_risk_asset_count"])

    def test_validation_parity_both_backends(self) -> None:
        for dis in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": dis}):
                with self.assertRaises(ValueError):
                    audit_wind_foundation_geotech(tables=[])
                with self.assertRaises(ValueError):
                    audit_wind_foundation_geotech(tables=[{"x": 0.0, "y": 0.0}], v_design_ms=5.0)
                with self.assertRaises(ValueError):
                    audit_wind_foundation_geotech(tables=[{"x": 0.0, "y": 0.0}], soil_class="quicksand")
                with self.assertRaises(ValueError):
                    audit_wind_foundation_geotech(tables=[{"x": 0.0, "y": 0.0, "n_piles": 0}])


if __name__ == "__main__":
    unittest.main()
