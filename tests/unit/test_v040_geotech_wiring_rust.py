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
                # R2 P2: ASCE 7-22 SI constants (B/C/D: 1000/750/590 m, 4.6 m floor); Exposure D @ 10m, 42 m/s = 1.282 kPa
                g_qz_c = audit_wind_foundation_geotech(
                    tables=[{"x": 0.0, "y": 0.0, "width_m": 4.0, "length_m": 2.0, "hub_height_m": 1.8}],
                    v_design_ms=42.0, exposure_category="C", k_zt=1.0, k_e=1.0,
                )
                self.assertAlmostEqual(g_qz_c["tables"][0]["q_z_kpa"], 0.919, places=2)
                g_qz_d = audit_wind_foundation_geotech(
                    tables=[{"x": 0.0, "y": 0.0, "width_m": 4.0, "length_m": 2.0, "hub_height_m": 10.0}],
                    v_design_ms=42.0, exposure_category="D", k_zt=1.0, k_e=1.0,
                )
                self.assertAlmostEqual(g_qz_d["tables"][0]["q_z_kpa"], 1.282, places=3)

                # R2 P1: Native tracker fields with BOTH x/y AND origin_m must match; is_tracker=None auto-infers tracker
                raw_trk = {"origin_m": [0.0, 0.0, 0.0], "tracker_width_m": 4.4, "axis_length_m": 60.0, "axis_azimuth_deg": 0.0, "stow_tilt_deg": 10.0, "n_piles": 6}
                xy_trk = {"x": 0.0, "y": 0.0, "tracker_width_m": 4.4, "axis_length_m": 60.0, "stow_tilt_deg": 10.0, "n_piles": 6}
                exp_trk = {**raw_trk, "width_m": 4.4, "length_m": 60.0}
                a_raw = audit_wind_foundation_geotech(tables=[raw_trk])
                a_xy = audit_wind_foundation_geotech(tables=[xy_trk])
                a_exp = audit_wind_foundation_geotech(tables=[exp_trk], is_tracker=True)
                self.assertTrue(a_raw["is_tracker"])
                self.assertTrue(a_xy["is_tracker"])
                self.assertEqual(a_raw["max_pile_uplift_kn"], a_exp["max_pile_uplift_kn"])
                self.assertEqual(a_xy["max_pile_uplift_kn"], a_exp["max_pile_uplift_kn"])
                self.assertGreater(a_raw["max_pile_uplift_kn"], 30.0)

                # R2/R3 P1: 45-deg and 90-deg layout rotations must preserve exact interior/perimeter/corner counts
                grid_0 = [
                    {"x": float(r * 16.0), "y": float(c * 9.0), "width_m": 12.0, "length_m": 4.2, "azimuth_deg": 0.0, "n_piles": 4}
                    for r in range(6) for c in range(6)
                ]
                zc_0 = audit_wind_foundation_geotech(tables=grid_0)["zone_counts"]
                for ang in (45.0, 90.0):
                    rad = math.radians(ang)
                    ca, sa = math.cos(rad), math.sin(rad)
                    grid_rot = [
                        {"x": t["x"] * ca + t["y"] * sa, "y": -t["x"] * sa + t["y"] * ca, "width_m": t["width_m"], "length_m": t["length_m"], "azimuth_deg": ang, "n_piles": 4}
                        for t in grid_0
                    ]
                    self.assertEqual(zc_0, audit_wind_foundation_geotech(tables=grid_rot)["zone_counts"])

                # R3 P1: Native plan_tracker_polygon_layout keys (axis_azimuth_deg / axis_tilt_deg) auto-infer tracker
                trk_native = {"origin_m": [0.0, 0.0, 0.0], "long_shed_m": 4.4, "larg_shed_m": 40.0, "axis_azimuth_deg": 0.0, "axis_tilt_deg": 0.0, "n_piles": 6}
                a_nat = audit_wind_foundation_geotech(tables=[trk_native])
                self.assertTrue(a_nat["is_tracker"])
                self.assertEqual(a_nat["aeroelastic_unstable_count"], 1)

                # R3 P1: Air-density K_e must NOT shrink physical hub gust speed v_hub
                a_ke_hi = audit_wind_foundation_geotech(tables=[raw_trk], v_design_ms=42.0, exposure_category="D", k_zt=1.5, k_e=1.0, validated_tracker_v_crit_ms=55.0)
                a_ke_lo = audit_wind_foundation_geotech(tables=[raw_trk], v_design_ms=42.0, exposure_category="D", k_zt=1.5, k_e=0.74, validated_tracker_v_crit_ms=55.0)
                self.assertEqual(a_ke_hi["tables"][0]["aero_safety_factor"], a_ke_lo["tables"][0]["aero_safety_factor"])
                self.assertEqual(a_ke_lo["aeroelastic_unstable_count"], 1)

                # R2 P2: Lateral-governed (NOT uplift-governed!) Broms sand embedment > 12.0 m
                g_lat = audit_wind_foundation_geotech(
                    tables=[{"x": 0.0, "y": 0.0, "width_m": 10.0, "length_m": 4.0, "tilt_deg": 55.0, "hub_height_m": 5.5, "n_piles": 1}],
                    v_design_ms=70.0, dead_load_kn_m2=1.8, soil_class="medium_sand", is_tracker=False, pile_yield_moment_knm=35.0,
                )
                self.assertGreater(g_lat["max_embed_depth_m"], 12.0)
                self.assertGreater(g_lat["bending_overstressed_count"], 0)
                self.assertFalse(g_lat["foundation_section_feasible"])

                # R2 P1: Omitting pile_yield_moment_knm must NOT silently pass section feasibility
                self.assertFalse(a_raw["bending_capacity_verified"])
                self.assertFalse(a_raw["foundation_section_feasible"])
                self.assertIsNone(a_raw["tables"][0]["pile_bending_utilization"])

                # R2 P1: Validated tracker critical speed compares against hub-height gust v_hub (Exposure D + K_zt=2 -> ~60 m/s > 55 m/s fails!)
                self.assertEqual(a_raw["aeroelastic_check_basis"], "unverified_requires_wind_tunnel_v_crit")
                self.assertEqual(a_raw["aeroelastic_unstable_count"], 1)
                a_val_ok = audit_wind_foundation_geotech(tables=[raw_trk], v_design_ms=42.0, exposure_category="C", k_zt=1.0, validated_tracker_v_crit_ms=55.0)
                self.assertEqual(a_val_ok["aeroelastic_check_basis"], "validated_hub_gust_v_crit")
                self.assertEqual(a_val_ok["aeroelastic_unstable_count"], 0)
                a_val_hill = audit_wind_foundation_geotech(tables=[raw_trk], v_design_ms=42.0, exposure_category="D", k_zt=2.0, validated_tracker_v_crit_ms=55.0)
                self.assertEqual(a_val_hill["aeroelastic_unstable_count"], 1)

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

        # P1 #6 & #7 + R2 regressions: real producer outputs carry exact coordinates (including non-table flood assets & clashes)
        nx = ny = 30
        z = [20.0 + 0.15 * y + 0.25 * abs(x - 15) - (1.2 if math.hypot(x - 15, y - 20) <= 2.2 else 0.0) for y in range(ny) for x in range(nx)]
        hydro = scene_pkg.analyze_dem_hydrology(
            z_grid=z, nx=nx, ny=ny, cell_size_m=10.0,
            asset_points=[((155.0, 205.0), 999), ((155.0, 25.0), 102)],  # 999 is a non-table inverter asset!
        )
        ga = scene_pkg.audit_site_layout_clashes(
            table_quads=[
                ((200.0, 50.0), (204.0, 50.0), (204.0, 52.0), (200.0, 52.0), 201),
                ((202.0, 50.0), (206.0, 50.0), (206.0, 52.0), (202.0, 52.0), 202),
            ],
        )
        mv = eng_pkg.simulate_mv_loadflow_and_short_circuit(
            edges=[(0, 1, 0.1, 0.1, 0.0, 300.0)], bus_rated_kw=[0.0, 5000.0], hourly_pu_p=[1.0],
        )
        tables = [
            {"id": 101, "x": 100.0, "y": 20.0, "z": 0.0, "width_m": 12.0, "length_m": 4.2, "tilt_deg": 25.0, "azimuth_deg": 0.0, "n_piles": 4},
            {"id": 102, "x": 155.0, "y": 25.0, "z": 0.0, "width_m": 12.0, "length_m": 4.2, "tilt_deg": 25.0, "azimuth_deg": 0.0, "n_piles": 4},
        ]
        geotech = audit_wind_foundation_geotech(tables=tables, v_design_ms=42.0, pile_yield_moment_knm=65.0)

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "Results").mkdir()
            dxf_meta = export_pv_layout_dxf(
                workspace=ws, output_name="ga_v040_real.dxf", tables=tables,
                hydrology=hydro, clash_audit=ga, geotech_wind=geotech, overwrite=True,
            )
            self.assertGreater(dxf_meta["entity_counts"]["drainage_gullies"], 0)
            self.assertGreater(dxf_meta["entity_counts"]["flood_markers"], 0)
            self.assertEqual(dxf_meta["entity_counts"]["clashes"], ga["total_clashes"])
            self.assertEqual(dxf_meta["unresolved_hydrology_markers"], 0)
            self.assertEqual(dxf_meta["unresolved_clash_markers"], 0)
            self.assertGreater(dxf_meta["entity_counts"]["wind_zone_markers"], 0)
            dxf_txt = Path(dxf_meta["dxf_path"]).read_text(encoding="ascii")
            self.assertIn("FLOOD:HIGH", dxf_txt)
            # Clash marker must be drawn at (202, 51) (true quad center), NOT erroneously at table 101 (x=100)
            self.assertTrue("10\n202\n20\n51\n" in dxf_txt or "10\n202.000000\n20\n51.000000\n" in dxf_txt)
            # Non-table flood asset 999 must be drawn at (155, 205)
            self.assertTrue("10\n155\n20\n205\n" in dxf_txt or "10\n155.000000\n20\n205.000000\n" in dxf_txt)

            # R2 P2 regression: incremental Excel updates must preserve earlier Civil_Hydro_Geotech sections!
            xlsx_path = ws / "Results" / "preconstruction_real.xlsx"
            inject_preconstruction_sheets_into_xlsx(xlsx_path, mv_powerflow=mv, hydrology=hydro)
            inj = inject_preconstruction_sheets_into_xlsx(xlsx_path, clash_audit=ga, geotech_wind=geotech)
            self.assertEqual(inj["sheet_count"], 1)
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
            self.assertIn(("ASCE 7-22 Geotech", "Design Wind Speed"), civ_dict)
            self.assertEqual(civ_dict[("ASCE 7-22 Geotech", "Section Feasible")], "Yes")

            # R3 P1: Excel must show Unverified when pile_yield_moment_knm is omitted
            geo_unv = audit_wind_foundation_geotech(tables=tables, v_design_ms=42.0)
            xlsx_unv = ws / "Results" / "unverified.xlsx"
            inject_preconstruction_sheets_into_xlsx(xlsx_unv, geotech_wind=geo_unv)
            wb2 = openpyxl.load_workbook(xlsx_unv)
            civ_u = {(r[0], r[1]): r[2] for r in wb2["Civil_Hydro_Geotech"].iter_rows(values_only=True) if r and r[0]}
            wb2.close()
            self.assertIn("Unverified", str(civ_u[("ASCE 7-22 Geotech", "Bending Overstressed / Aero Flags")]))
            self.assertEqual(civ_u[("ASCE 7-22 Geotech", "Section Feasible")], "No (Unverified)")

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
