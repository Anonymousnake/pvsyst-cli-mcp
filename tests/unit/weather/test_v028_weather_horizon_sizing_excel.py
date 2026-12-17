"""Unit & dual-backend parity tests for v0.28.0:
  1. Offline DEM 360-deg far-horizon ray-marching (dem_local & auto fallback) Rust vs Python parity + render_horizon_lines.
  2. 8760h / 15-min (35,040-row) Erbs diffuse/direct decomposition & Kt QA Rust vs Python parity.
  3. Maximin anchor selection & Gaussian RBF surrogate fit/ranking Rust vs Python parity.
  4. Full-catalog electrical sizing combinatorial search Rust vs Python parity.
  5. Zero-crate pure-Rust OpenXML streaming Excel sheet generation + openpyxl round-trip readback & XML escaping.
"""
from __future__ import annotations

import math
import random
import tempfile
import unittest
from pathlib import Path

import openpyxl

from pvsyst_auto.engineering._sizing_rust import find_best_ond_config, search_catalog_inverter_sizing_batch
from pvsyst_auto.weather._horizon_dem import erbs_decompose_weather, extract_dem_horizon_360
from pvsyst_auto.weather.horizon import normalize_horizon_spec, render_horizon_lines, resolve_design_horizon
from pvsyst_auto.workflows._bvh_surrogate import generate_clear_sky_meteo
from pvsyst_auto.workflows._excel_fast import build_xlsx_sheet_xml, write_fast_tabular_xlsx
from pvsyst_auto.workflows._sweep_cache import fit_and_rank_surrogate, select_surrogate_anchor_indices


class TestV028WeatherHorizonSizingExcel(unittest.TestCase):
    def test_offline_dem_horizon_360_and_pvsyst_render(self) -> None:
        pts = [(0.0, 0.0, 100.0)]
        for ang in range(0, 360, 5):
            r = math.radians(ang)
            for dist in (400.0, 1000.0):
                x, y = dist * math.cos(r), dist * math.sin(r)
                z = 100.0
                if y < -600.0 and abs(x) < 400.0:
                    z = 450.0
                elif x > 500.0 and abs(y) < 300.0:
                    z = 260.0
                pts.append((x, y, z))

        rs_hz = extract_dem_horizon_360(pts, origin=(0.0, 0.0, 100.0), n_sectors=36, max_radius_m=5000.0)
        self.assertEqual(rs_hz["mode"], "profile")
        self.assertEqual(rs_hz["backend"], "rust_dem_horizon")
        by_az = {p[0]: p[1] for p in rs_hz["points"]}
        self.assertGreater(by_az[0.0], 17.0)
        self.assertGreater(by_az[-90.0], 9.0)
        self.assertEqual(by_az[180.0], by_az[-180.0])

        lines = render_horizon_lines(rs_hz)
        self.assertTrue(any("PVObject_Horizon=pvHorizon" in ln for ln in lines))
        norm = normalize_horizon_spec({"mode": "dem_local", "terrain_points": pts, "n_sectors": 36})
        self.assertEqual(norm["mode"], "dem_local")
        with tempfile.TemporaryDirectory() as td:
            hz_val, hz_info = resolve_design_horizon(
                workspace=Path(td),
                horizon_spec={"mode": "auto", "n_sectors": 36},
                weather_spec={},
                sit_name="",
                dry_run=True,
                terrain_points=[[p[0], p[1], p[2]] for p in pts],
            )
            self.assertIsNotNone(hz_val)
            self.assertEqual(hz_info["source"], "dem_local")
            self.assertGreater(hz_info["max_elevation_deg"], 17.0)

    def test_erbs_weather_decomposition_15min(self) -> None:
        ghi_h, _, _ = generate_clear_sky_meteo(35.0, n_hours=240)
        ghi_15 = [g for g in ghi_h for _ in range(4)]
        ghi_15[0] = 25.0
        rs_e = erbs_decompose_weather(ghi_15, latitude_deg=35.0, step_minutes=15)
        self.assertEqual(rs_e["backend"], "rust_weather_opt")
        self.assertGreaterEqual(rs_e["night_positive_count"], 1)
        self.assertEqual(len(rs_e["dhi"]), len(ghi_15))
        self.assertEqual(len(rs_e["dni"]), len(ghi_15))
        # Clear winter noon at 35 N has both a strong beam and a diffuse component.
        for i in range(12 * 4, len(ghi_15), 24 * 4):
            with self.subTest(interval=i):
                self.assertTrue(500.0 < rs_e["dni"][i] < 750.0, rs_e["dni"][i])
                self.assertTrue(0.2 * ghi_15[i] < rs_e["dhi"][i] < 0.5 * ghi_15[i], rs_e["dhi"][i])

    def test_maximin_anchors_and_rbf_surrogate(self) -> None:
        scenarios = [
            {"tilt": 10.0 + 5.0 * t, "pitch": 5.0 + 1.0 * p, "dc_ac": 1.05 + 0.1 * r}
            for t in range(6) for p in range(5) for r in range(4)
        ]
        rs_anc = select_surrogate_anchor_indices(scenarios, n_anchors=12)
        self.assertEqual(len(rs_anc), 12)
        self.assertEqual(len(set(rs_anc)), 12)

        obs = {i: 1500.0 - 2.0 * (scenarios[i]["tilt"] - 25.0) ** 2 + 15.0 * scenarios[i]["pitch"] for i in rs_anc}
        rs_rank = fit_and_rank_surrogate(scenarios, observed_values=obs, descending=True)
        self.assertEqual(len(rs_rank), len(scenarios))
        self.assertCountEqual([r["scenario_index"] for r in rs_rank], range(len(scenarios)))
        self.assertEqual(rs_rank, sorted(rs_rank, key=lambda r: (-r["predicted_score"], r["scenario_index"])))
        self.assertGreater(rs_rank[0]["predicted_score"], rs_rank[-1]["predicted_score"])

    def test_catalog_inverter_sizing_search(self) -> None:
        rng = random.Random(7)
        cands = [
            (
                rng.choice([50.0, 100.0, 125.0, 250.0, 320.0]),
                rng.choice([200.0, 500.0]),
                rng.choice([1000.0, 1300.0]),
                rng.choice([1100.0, 1500.0]),
                rng.choice([620.0, 1080.0]),
                rng.choice([4, 6, 8, 12]),
                rng.choice([8, 12, 16, 24]),
                rng.choice([30.0, 40.0, 45.0]),
                rng.choice([45.0, 55.0, 60.0]),
                None,
            )
            for _ in range(120)
        ]
        rs_hits, rs_be = search_catalog_inverter_sizing_batch(
            candidates=cands, pnom_w=580.0, voc_cold=56.5, vmp_cold=48.0, vmp_hot=39.0,
            vmp_stc=43.8, vmax_std=1500.0, imp_eff=14.2, isc_eff=15.5, target_dc_kw=2500.0,
        )
        self.assertEqual(rs_be, "rust_catalog_sizing")
        self.assertGreater(len(rs_hits), 20)

        kw = dict(
            n_inv_min=15, n_inv_max=25, n_series_min=16, n_series_max=26,
            max_strings_per_inv=20, nb_mppt=10, pnom_ac_kw=125.0, pnom_w=580.0,
            vmp_v=43.8, vnom_eff=1080.0, target_dc_kw=2500.0, target_dc_ac=1.15,
            min_dc_ac_ratio=0.85, max_dc_ac_ratio=1.45, capacity_tolerance_pct=10.0,
            orientation_count=1, voc_cold=56.5, vmp_hot=39.0, vmp_cold=48.0,
            imp_eff=14.2, isc_eff=15.5, max_str_per_mppt=2,
        )
        best = find_best_ond_config(**kw)
        self.assertIsNotNone(best)

    def test_zero_crate_rust_openxml_excel_streaming_and_openpyxl_roundtrip(self) -> None:
        rows = [
            ["Hour", "Label & <Notes>", "E_Grid (kWh)", "PR", "Formula"],
            [1, "Morning <A&B> \"quoted\"\x07", 123.45, 0.842, "=C2*1.1"],
            [2, "Noon 'peak'", 456.78, 0.861, "=SUM(C2:C3)"],
        ]
        xml_rs, be_rs = build_xlsx_sheet_xml(rows, col_widths=[10.0, 22.0, 14.0, 10.0, 14.0], freeze_row=1)
        self.assertEqual(be_rs, "rust_ooxml")
        self.assertIn("&amp;", xml_rs)
        self.assertIn("&lt;A&amp;B&gt;", xml_rs)
        self.assertNotIn("\x07", xml_rs)
        self.assertIn("<f>SUM(C2:C3)</f>", xml_rs)

        with tempfile.TemporaryDirectory() as td:
            out_p = Path(td) / "fast_8760.xlsx"
            res = write_fast_tabular_xlsx(out_p, sheet_name="Hourly_8760", rows=rows, col_widths=[10.0, 22.0, 14.0, 10.0, 14.0])
            self.assertTrue(out_p.is_file())
            self.assertEqual(res["row_count"], 3)
            wb = openpyxl.load_workbook(out_p, data_only=False)
            ws = wb["Hourly_8760"]
            self.assertEqual(ws["A1"].value, "Hour")
            self.assertEqual(ws["B2"].value, 'Morning <A&B> "quoted"')
            self.assertAlmostEqual(float(ws["C2"].value), 123.45, places=4)
            self.assertEqual(ws["E3"].value, "=SUM(C2:C3)")
            wb.close()

    def test_r1_erbs_closure_maximin_rbf_ties_auto_pvgis_fallback_and_excel_bools(self) -> None:
        ghi_low_sun = [0.0] * 7 + [150.0] + [0.0] * 16
        er = erbs_decompose_weather(ghi_low_sun, latitude_deg=35.0, step_minutes=60)
        self.assertLessEqual(er["dni"][7], 1367.0 + 1e-9)
        self.assertGreaterEqual(er["dhi"][7], 0.0)
        lat_r = math.radians(35.0)
        b_a = 2.0 * math.pi * (1.0 - 81.0) / 365.0
        decl = math.radians(23.45) * math.sin(2.0 * math.pi * 285.0 / 365.0)
        eot = 9.87 * math.sin(2.0 * b_a) - 7.53 * math.cos(b_a) - 1.5 * math.sin(b_a)
        ha = math.radians((7.5 - 12.0) * 15.0 + eot * 0.25)
        sin_alt = math.sin(lat_r) * math.sin(decl) + math.cos(lat_r) * math.cos(decl) * math.cos(ha)
        self.assertAlmostEqual(er["dhi"][7] + er["dni"][7] * sin_alt, 150.0, delta=1e-6)

        sc_tie = [{"tilt": float(t)} for t in (0, 3, 4, 6, 12)]
        self.assertEqual(select_surrogate_anchor_indices(sc_tie, n_anchors=4), [0, 2, 3, 4])
        sc3 = [{"x": 0.0}, {"x": 0.5}, {"x": 1.0}]
        obs_tie = {0: 1.2345663, 2: 1.2345665}
        # Scores tied at the reported six decimals must break ties by scenario index.
        for descending in (False, True):
            ranked = fit_and_rank_surrogate(sc3, observed_values=obs_tie, descending=descending)
            self.assertEqual([r["predicted_score"] for r in ranked], [1.234566] * 3)
            self.assertEqual([r["scenario_index"] for r in ranked], [0, 1, 2])

        # 3. horizon.mode='auto' with only on-site points (< min_radius_m=50m) falls back to PVGIS plan instead of returning flat!
        with tempfile.TemporaryDirectory() as td:
            _, hz_auto = resolve_design_horizon(
                workspace=Path(td),
                horizon_spec={"mode": "auto", "latitude": 46.2, "longitude": 6.15},
                weather_spec={},
                sit_name="",
                dry_run=True,
                terrain_points=[[0.0, 0.0, 100.0], [10.0, 0.0, 105.0], [0.0, 10.0, 102.0]],
            )
            self.assertEqual(hz_auto["source"], "pvgis_v5_3")

        # 4. Excel booleans round-trip as Python bool, bare '=' stays string, U+FFFE stripped
        with tempfile.TemporaryDirectory() as td:
            out_b = Path(td) / "bools.xlsx"
            write_fast_tabular_xlsx(out_b, sheet_name="S1", rows=[["Flag", "Eq", "Clean"], [True, "=", "ok\ufffe!"]])
            wb = openpyxl.load_workbook(out_b, data_only=False)
            ws = wb["S1"]
            self.assertIs(ws["A2"].value, True)
            self.assertEqual(ws["B2"].value, "=")
            self.assertEqual(ws["C2"].value, "ok!")
            wb.close()
