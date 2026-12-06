"""Dual-backend Rust vs pure-Python parity & physics tests for v0.32.0:
1. 8,760h IEC 60287 dynamic thermal cable power-flow & 25-year TCO economic cross-section optimizer
2. DEM slope-constrained site access roads, turning pads, corridor exclusion merging & perimeter fence
"""
from __future__ import annotations

import math
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pvsyst_auto.engineering._cable_tco import optimize_cable_tco_8760
from pvsyst_auto.engineering.electrical_bom import compute_electrical_bom_and_routing
from pvsyst_auto.scene._civil_roads import merge_civil_road_exclusions, plan_site_roads_and_fence
from pvsyst_auto.scene.dxf_export import export_pv_layout_dxf
from pvsyst_auto.scene.reader import plan_ground_polygon_layout
from pvsyst_auto.scene.terrain import build_terrain_mesh
from pvsyst_auto.workflows.preview_html import generate_interactive_preview_html


class TestV032CableTcoAndCivilRoads(unittest.TestCase):
    def test_cable_tco_8760_thermal_physics_and_rust_python_parity(self) -> None:
        feeders = [
            {"id": "DC-STR-01", "length_1way_m": 80.0, "i_rated_a": 24.0, "v_nom_v": 1100.0, "is_three_phase": False, "metal": "Copper", "burial_mode": "air", "max_vdrop_pct": 2.5, "min_section_mm2": 4.0},
            {"id": "AC-INV-01", "length_1way_m": 100.0, "i_rated_a": 220.0, "v_nom_v": 800.0, "is_three_phase": True, "metal": "Aluminium", "power_factor": 0.95, "burial_mode": "direct_buried", "max_vdrop_pct": 3.0, "min_section_mm2": 16.0},
            {"id": "AC-CAP-02", "length_1way_m": 150.0, "i_rated_a": 160.0, "v_nom_v": 800.0, "is_three_phase": True, "metal": "Copper", "power_factor": -0.95, "burial_mode": "direct_buried", "max_vdrop_pct": 2.5, "min_section_mm2": 16.0},
        ]
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "0"}):
            res_rs = optimize_cable_tco_8760(feeders=feeders, electricity_price_usd_kwh=0.10, soil_rho_km_w=1.5)
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            res_py = optimize_cable_tco_8760(feeders=feeders, electricity_price_usd_kwh=0.10, soil_rho_km_w=1.5)

        self.assertEqual(res_rs["backend"], "rust_cable_tco")
        self.assertEqual(res_py["backend"], "python_cable_tco")
        self.assertEqual(res_rs["total_tco_savings_usd"], res_py["total_tco_savings_usd"])
        self.assertEqual(res_rs["optimal_annual_loss_kwh"], res_py["optimal_annual_loss_kwh"])
        self.assertEqual(res_rs["max_conductor_temp_c"], res_py["max_conductor_temp_c"])
        self.assertEqual(res_rs["feeders"], res_py["feeders"])
        # Under high electricity tariff ($0.10/kWh), TCO optimizer should upsize at least one long feeder and save net TCO
        self.assertGreater(res_rs["upsized_feeder_count"], 0)
        self.assertGreater(res_rs["total_tco_savings_usd"], 0.0)
        self.assertGreater(res_rs["annual_energy_recovered_kwh"], 0.0)
        self.assertTrue(res_rs["all_compliant"])

        # Integration into compute_electrical_bom_and_routing
        bom = compute_electrical_bom_and_routing(
            electrical={"n_inverters": 2, "n_strings_total": 16, "modules_per_string": 24, "vmp_stc": 42.0, "imp_stc": 13.5, "inverter_ac_kw": 125.0},
            tables=[{"x": float(i * 15), "y": 20.0, "z": 0.0, "width_m": 12.0, "length_m": 4.0} for i in range(4)],
            options={"optimize_tco": {"electricity_price_usd_kwh": 0.09}},
        )
        self.assertIn("cable_tco", bom)
        self.assertTrue(bom["cable_tco"]["enabled"])
        self.assertEqual(bom["cable_tco"]["feeder_count"], len(bom["routes"]["dc_routes"]) + len(bom["routes"]["ac_routes"]))

        # Validation parity
        for dis in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": dis}):
                with self.assertRaises(ValueError):
                    optimize_cable_tco_8760(feeders=feeders, load_frac_8760=[float("nan")], tamb_8760=[25.0], ghi_8760=[500.0])

    def test_civil_roads_fence_exclusion_repack_dxf_and_webgl2_parity(self) -> None:
        site = [[0.0, 0.0], [260.0, 0.0], [260.0, 200.0], [0.0, 200.0]]
        excl = [[[100.0, 70.0], [140.0, 70.0], [140.0, 120.0], [100.0, 120.0]]]
        # Gentle hill with a steep ridge in the middle so slope-constrained A* routes around it cleanly
        dem_pts = [
            [float(x), float(y), 5.0 + 2.0 * math.sin(x / 60.0) + 1.5 * math.cos(y / 50.0)]
            for x in range(-20, 281, 20)
            for y in range(-20, 221, 20)
        ]
        mesh = build_terrain_mesh({"points": dem_pts})
        pads = [[70.0, 60.0], [190.0, 60.0], [190.0, 150.0], [70.0, 150.0]]

        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "0"}):
            civ_rs = plan_site_roads_and_fence(
                site_polygon=site, exclusion_zones=excl, terrain=mesh,
                substation_pt=[10.0, 10.0], pad_points=pads, max_road_slope_deg=8.0, grid_step_m=5.0,
            )
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            civ_py = plan_site_roads_and_fence(
                site_polygon=site, exclusion_zones=excl, terrain=mesh,
                substation_pt=[10.0, 10.0], pad_points=pads, max_road_slope_deg=8.0, grid_step_m=5.0,
            )

        self.assertEqual(civ_rs["backend"], "rust_civil_roads")
        self.assertEqual(civ_py["backend"], "python_civil_roads")
        self.assertEqual(civ_rs["road_count"], 4)
        self.assertAlmostEqual(civ_rs["total_road_length_m"], civ_py["total_road_length_m"], places=1)
        self.assertAlmostEqual(civ_rs["fence_length_m"], civ_py["fence_length_m"], places=1)
        self.assertAlmostEqual(civ_rs["estimated_road_earthwork_m3"], civ_py["estimated_road_earthwork_m3"], places=1)
        self.assertTrue(civ_rs["all_slope_compliant"])
        self.assertGreater(civ_rs["fence_length_m"], 880.0)

        # Merging civil road corridors into exclusion zones honestly carves out PV layout capacity
        lay_raw = plan_ground_polygon_layout(
            site, tilt_deg=20.0, azimuth_deg=0.0, pitch_m=8.0,
            module_width_m=1.134, module_length_m=2.278, module_rows=2, exclusion_zones=excl,
        )
        merged_excl = merge_civil_road_exclusions(excl, civ_rs)
        lay_carved = plan_ground_polygon_layout(
            site, tilt_deg=20.0, azimuth_deg=0.0, pitch_m=8.0,
            module_width_m=1.134, module_length_m=2.278, module_rows=2, exclusion_zones=merged_excl,
        )
        self.assertLess(lay_carved["total_modules"], lay_raw["total_modules"])
        self.assertGreater(lay_carved["total_modules"], 0)

        # DXF PV_ROADS & PV_FENCE layer export + WebGL2 preview embedding
        with tempfile.TemporaryDirectory(prefix="pvsyst_v032_civil_") as tmp:
            ws = Path(tmp)
            (ws / "Results").mkdir(parents=True, exist_ok=True)
            dxf_meta = export_pv_layout_dxf(
                workspace=ws, output_name="site_civil.dxf", site_polygon=site,
                exclusion_zones=excl, tables=lay_carved["tables"][:20], civil_roads=civ_rs, overwrite=True,
            )
            self.assertIn("PV_ROADS", dxf_meta["layers"])
            self.assertIn("PV_FENCE", dxf_meta["layers"])
            self.assertEqual(dxf_meta["entity_counts"]["roads"], 4)
            self.assertEqual(dxf_meta["entity_counts"]["fence"], 1)

            html_p = ws / "Results" / "civil_preview.html"
            generate_interactive_preview_html(
                output_path=html_p,
                scene={"site_polygon": site, "tables": lay_carved["tables"][:20], "civil_roads": civ_rs["roads"], "civil_fence": civ_rs["fence_polygon"]},
                overwrite=True,
            )
            txt = html_p.read_text(encoding="utf-8")
            self.assertIn("civil_roads", txt)
            self.assertIn("civil_fence", txt)

    def test_codex_r1_regressions_parity_signed_overvoltage_min_section_and_coarse_pads(self) -> None:
        # 1. Leading PF voltage sag must NOT be counted as overvoltage; min_section=800 -> compliant=False; 24h profile annualized
        f_sag = [{"id": "CAP", "length_1way_m": 250.0, "i_rated_a": 200.0, "v_nom_v": 400.0, "is_three_phase": True, "metal": "Copper", "power_factor": -0.8, "x_ohm_per_km": 0.4, "max_vdrop_pct": 1.0, "min_section_mm2": 400.0}]
        for dis in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": dis}):
                r_sag = optimize_cable_tco_8760(feeders=f_sag, load_frac_8760=[1.0] * 24, tamb_8760=[25.0] * 24, ghi_8760=[800.0] * 24, electricity_price_usd_kwh=1.0, discount_rate=0.0, project_life_years=1, annual_degradation=0.0)
                self.assertEqual(r_sag["feeders"][0]["baseline"]["overvoltage_hours"], 0)
                # Annualized kWh == pv_loss_cost_usd at $1/kWh, 0% discount, 1 year
                self.assertAlmostEqual(r_sag["feeders"][0]["baseline"]["annual_loss_kwh"], r_sag["feeders"][0]["baseline"]["pv_loss_cost_usd"], places=1)
                r_big = optimize_cable_tco_8760(feeders=[{"id": "BIG", "length_1way_m": 50.0, "i_rated_a": 50.0, "v_nom_v": 800.0, "min_section_mm2": 800.0}], load_frac_8760=[0.5] * 24, tamb_8760=[25.0] * 24, ghi_8760=[500.0] * 24)
                self.assertFalse(r_big["all_compliant"])

        # 2. Distinct pads on coarse 20m grid produce non-zero 2-point road; Rust & Python match corridors identically on symmetric detour
        site = [[0.0, 0.0], [100.0, 0.0], [100.0, 100.0], [0.0, 100.0]]
        excl = [[[40.0, 40.0], [60.0, 40.0], [60.0, 60.0], [40.0, 60.0]]]
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "0"}):
            c_rs = plan_site_roads_and_fence(site_polygon=site, substation_pt=[10.0, 30.0], pad_points=[[31.0, 31.0], [49.0, 49.0]], grid_step_m=20.0)
            s_rs = plan_site_roads_and_fence(site_polygon=site, exclusion_zones=excl, substation_pt=[10.0, 50.0], pad_points=[[90.0, 50.0]], grid_step_m=10.0)
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            c_py = plan_site_roads_and_fence(site_polygon=site, substation_pt=[10.0, 30.0], pad_points=[[31.0, 31.0], [49.0, 49.0]], grid_step_m=20.0)
            s_py = plan_site_roads_and_fence(site_polygon=site, exclusion_zones=excl, substation_pt=[10.0, 50.0], pad_points=[[90.0, 50.0]], grid_step_m=10.0)
        self.assertGreater(c_rs["roads"][1]["length_m"], 20.0)
        self.assertEqual(len(c_rs["roads"][1]["points"]), 2)
        self.assertEqual(c_rs["roads"], c_py["roads"])
        self.assertEqual(s_rs["roads"], s_py["roads"])
        self.assertEqual(s_rs["corridor_polygons"], s_py["corridor_polygons"])


if __name__ == "__main__":
    unittest.main()
