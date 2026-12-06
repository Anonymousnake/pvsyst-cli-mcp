"""Dual-backend Rust vs pure-Python parity & physics tests for v0.34.0:
Multi-Year Bankable TMY Synthesis (Sandia-style weighted daily Finkelstein-Schafer + IAV / P50-P99 + 50y Gumbel wind)
and 8,760h Tracker Wind-Stow Hysteresis + Marion Tilt-Driven Snow-Shedding Loss Engine.
"""
from __future__ import annotations

import calendar
import math
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pvsyst_auto._accel import get_rust_core
from pvsyst_auto.weather._tmy_stow import (
    simulate_wind_stow_and_snow,
    synthesize_bankable_tmy,
    write_pvsyst_tmy_csv,
)
from pvsyst_auto.weather.preparation import inspect_weather_csv
from pvsyst_auto.workflows._bvh_surrogate import generate_clear_sky_meteo


def _build_multiyear_dataset(n_years: int = 10, start_year: int = 2014):
    base_ghi, base_dhi, base_tamb = generate_clear_sky_meteo(35.0, n_hours=8760)
    years, months, days, hours, ghi, dhi, tamb, wind = [], [], [], [], [], [], [], []
    mdays_std = (31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
    for yi in range(n_years):
        y = start_year + yi
        scale = 0.90 + 0.022 * yi
        t_off = (yi - n_years / 2.0) * 0.35
        h_idx = 0
        for m in range(1, 13):
            d_max = 29 if (m == 2 and calendar.isleap(y)) else mdays_std[m - 1]
            for d in range(1, d_max + 1):
                for h in range(24):
                    src_i = min(8759, h_idx)
                    g = base_ghi[src_i] * scale * (0.97 + 0.06 * math.sin((y * 7 + m * 3 + d) * 0.4))
                    dv = min(g, base_dhi[src_i] * scale)
                    ta = base_tamb[src_i] + t_off
                    wv = 3.5 + 2.0 * abs(math.sin((h_idx + yi * 13) * 0.05))
                    if m == 2 and d == 29 and h == 12:
                        wv = 24.0 + yi * 0.4
                    elif m == 11 and d == 15 and h == 14:
                        wv = 18.0 + yi * 0.8
                    years.append(y); months.append(m); days.append(d); hours.append(h)
                    ghi.append(round(g, 3)); dhi.append(round(dv, 3)); tamb.append(round(ta, 3)); wind.append(round(wv, 3))
                    if not (m == 2 and d == 29):
                        h_idx += 1
    return years, months, days, hours, ghi, dhi, tamb, wind


class TestV034TmyWindSnow(unittest.TestCase):
    def test_multiyear_tmy_synthesis_parity_and_pvsyst_csv_roundtrip(self) -> None:
        years, months, days, hours, ghi, dhi, tamb, wind = _build_multiyear_dataset(n_years=10)
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "0"}):
            has_rs = get_rust_core() is not None
            r_rs = synthesize_bankable_tmy(
                years=years, months=months, days=days, hours=hours,
                ghi=ghi, dhi=dhi, tamb=tamb, wind_vel=wind,
            )
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            r_py = synthesize_bankable_tmy(
                years=years, months=months, days=days, hours=hours,
                ghi=ghi, dhi=dhi, tamb=tamb, wind_vel=wind,
            )

        if has_rs:
            self.assertEqual(r_rs["backend"], "rust_tmy_fs")
        self.assertEqual(r_py["backend"], "python_tmy_fs")
        self.assertEqual(r_rs["tmy_hours"], 8760)
        self.assertEqual(r_rs["selected_year_by_month"], r_py["selected_year_by_month"])
        self.assertEqual(r_rs["fs_score_by_month"], r_py["fs_score_by_month"])
        self.assertEqual(r_rs["bankable_resource"], r_py["bankable_resource"])
        self.assertEqual(r_rs["extreme_wind_50y"], r_py["extreme_wind_50y"])
        self.assertEqual(r_rs["complete_years_count"], 10)

        br = r_rs["bankable_resource"]
        self.assertTrue(br["available"])
        self.assertGreater(br["measured_iav_pct"], 2.0)
        self.assertGreaterEqual(br["p50_ghi_kwh_m2"], br["p75_ghi_kwh_m2"])
        self.assertGreaterEqual(br["p75_ghi_kwh_m2"], br["p90_ghi_kwh_m2"])
        self.assertGreaterEqual(br["p90_ghi_kwh_m2"], br["p95_ghi_kwh_m2"])
        self.assertGreaterEqual(br["p95_ghi_kwh_m2"], br["p99_ghi_kwh_m2"])
        ew = r_rs["extreme_wind_50y"]
        self.assertTrue(ew["available"])
        self.assertGreaterEqual(ew["max_observed_wind_ms"], 24.0)
        self.assertGreaterEqual(ew["gumbel_v50_ms"], ew["max_observed_wind_ms"])
        self.assertAlmostEqual(ew["dynamic_pressure_q50_pa"], 0.5 * 1.225 * ew["gumbel_v50_ms"] ** 2, delta=0.5)

        # Round-trip export to PVsyst standard hourly TMY CSV (generic TMY year 1990)
        with tempfile.TemporaryDirectory(prefix="pvsyst_tmy_") as tmp:
            csv_path = write_pvsyst_tmy_csv(
                r_rs, Path(tmp) / "site_tmy.csv",
                site="TestSite", country="China", latitude_deg=35.0, longitude_deg=105.0, altitude_m=1200.0, time_zone=8.0,
            )
            qa = inspect_weather_csv(csv_path)
            self.assertTrue(qa["valid"], msg=f"TMY CSV failed QA: {qa.get('issues')}")
            self.assertEqual(qa["expected_year"], 1990)
            self.assertEqual(qa["rows"], 8760)
            self.assertEqual(qa["missing_hours"], 0)

    def test_r1_regressions_single_year_leap_validation_and_legal_clock(self) -> None:
        # 1. Single complete year marks bankable IAV/P50-P99 and 50y Gumbel unavailable (never fakes 0% IAV)
        y1, m1, d1, h1, g1, dh1, t1, w1 = _build_multiyear_dataset(n_years=1, start_year=2021)
        for dis in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": dis}):
                r1 = synthesize_bankable_tmy(years=y1, months=m1, days=d1, hours=h1, ghi=g1, dhi=dh1, tamb=t1, wind_vel=w1)
                self.assertFalse(r1["bankable_resource"]["available"])
                self.assertIsNone(r1["bankable_resource"]["measured_iav_pct"])
                self.assertFalse(r1["extreme_wind_50y"]["available"])
                self.assertIsNone(r1["extreme_wind_50y"]["gumbel_v50_ms"])

        # 2. Invalid non-leap Feb 29 (2023-02-29) is rejected BEFORE wind aggregation in both backends
        y_bad = list(y1) + [2023]
        m_bad = list(m1) + [2]
        d_bad = list(d1) + [29]
        h_bad = list(h1) + [12]
        g_bad = list(g1) + [100.0]
        dh_bad = list(dh1) + [50.0]
        t_bad = list(t1) + [5.0]
        w_bad = list(w1) + [35.0]
        for dis in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": dis}):
                with self.assertRaises(ValueError):
                    synthesize_bankable_tmy(years=y_bad, months=m_bad, days=d_bad, hours=h_bad, ghi=g_bad, dhi=dh_bad, tamb=t_bad, wind_vel=w_bad)

        # 3. Wind peaks at month boundaries are preserved (smooth_wind=False default)
        w1_peak = list(w1)
        w1_peak[743] = 16.0
        w1_peak[744] = 6.0
        r_pk = synthesize_bankable_tmy(years=y1, months=m1, days=d1, hours=h1, ghi=g1, dhi=dh1, tamb=t1, wind_vel=w1_peak)
        self.assertEqual(r_pk["series"]["wind_vel_ms"][743], 16.0)

        # 4. Legal-time longitude/timezone offset & non-zero stow row shading parity
        ghi, dhi, tamb = generate_clear_sky_meteo(35.0, n_hours=8760)
        w_high = [18.0] * 8760
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "0"}):
            clk_rs = simulate_wind_stow_and_snow(
                latitude_deg=35.0, longitude_deg=105.0, time_zone_hours=8.0,
                ghi=ghi, dhi=dhi, tamb=tamb, wind_vel=w_high, is_tracker=True, stow_angle_deg=30.0, gcr=0.5,
            )
            clk_lo_gcr = simulate_wind_stow_and_snow(
                latitude_deg=35.0, longitude_deg=105.0, time_zone_hours=8.0,
                ghi=ghi, dhi=dhi, tamb=tamb, wind_vel=w_high, is_tracker=True, stow_angle_deg=30.0, gcr=0.1,
            )
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            clk_py = simulate_wind_stow_and_snow(
                latitude_deg=35.0, longitude_deg=105.0, time_zone_hours=8.0,
                ghi=ghi, dhi=dhi, tamb=tamb, wind_vel=w_high, is_tracker=True, stow_angle_deg=30.0, gcr=0.5,
            )
        self.assertEqual(clk_rs["poa_after_stow_kwh_m2"], clk_py["poa_after_stow_kwh_m2"])
        # Higher GCR causes more row-to-row shading at nonzero 30 deg stow angle
        self.assertLess(clk_rs["poa_after_stow_kwh_m2"], clk_lo_gcr["poa_after_stow_kwh_m2"])

    def test_wind_stow_hysteresis_and_marion_snow_physics_and_parity(self) -> None:
        ghi, dhi, tamb = generate_clear_sky_meteo(42.0, n_hours=8760)
        wind = [4.0] * 8760
        for start in range(200, 8400, 350):
            wind[start + 10] = 18.0
            wind[start + 11] = 13.5
            wind[start + 12] = 13.0
            wind[start + 13] = 10.0
        # Realistic winter freeze-thaw temperatures (-1.5 to -4 C) where Marion solar-heated sliding activates
        tamb_cold = [min(-1.5, t - 12.0) if (h < 1400 or h > 7800) else t for h, t in enumerate(tamb)]
        snow_mm = [3.5 if (h in (120, 121, 300, 301, 500, 501, 8000, 8001)) else 0.0 for h in range(8760)]
        snow_cm = [0.0] * 8760
        for h in range(120, 180):
            snow_cm[h] = 12.0 if h < 150 else 6.0

        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "0"}):
            has_rs = get_rust_core() is not None
            tr_rs = simulate_wind_stow_and_snow(
                latitude_deg=42.0, ghi=ghi, dhi=dhi, tamb=tamb_cold, wind_vel=wind,
                is_tracker=True, v_stow_enter_ms=15.0, v_stow_exit_ms=12.0, min_stow_hours=2,
                snow_precip_mm=snow_mm, include_hourly_factors=True,
            )
            flat_sn = simulate_wind_stow_and_snow(
                latitude_deg=42.0, ghi=ghi, dhi=dhi, tamb=tamb_cold, wind_vel=[2.0] * 8760,
                is_tracker=False, tilt_deg=10.0, snow_precip_mm=snow_mm,
            )
            steep_sn = simulate_wind_stow_and_snow(
                latitude_deg=42.0, ghi=ghi, dhi=dhi, tamb=tamb_cold, wind_vel=[2.0] * 8760,
                is_tracker=False, tilt_deg=45.0, snow_precip_mm=snow_mm,
            )
            depth_rs = simulate_wind_stow_and_snow(
                latitude_deg=42.0, ghi=ghi, dhi=dhi, tamb=tamb_cold, wind_vel=[2.0] * 8760,
                is_tracker=False, tilt_deg=25.0, snow_depth_cm=snow_cm,
            )
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
            tr_py = simulate_wind_stow_and_snow(
                latitude_deg=42.0, ghi=ghi, dhi=dhi, tamb=tamb_cold, wind_vel=wind,
                is_tracker=True, v_stow_enter_ms=15.0, v_stow_exit_ms=12.0, min_stow_hours=2,
                snow_precip_mm=snow_mm, include_hourly_factors=True,
            )
            depth_py = simulate_wind_stow_and_snow(
                latitude_deg=42.0, ghi=ghi, dhi=dhi, tamb=tamb_cold, wind_vel=[2.0] * 8760,
                is_tracker=False, tilt_deg=25.0, snow_depth_cm=snow_cm,
            )

        if has_rs:
            self.assertEqual(tr_rs["backend"], "rust_wind_stow_snow")
        self.assertEqual(tr_py["backend"], "python_wind_stow_snow")
        for key in (
            "poa_normal_kwh_m2", "poa_after_stow_kwh_m2", "poa_effective_kwh_m2",
            "wind_stow_loss_pct", "snow_loss_pct", "total_weather_derate_loss_pct",
            "stow_hours", "daylight_stow_hours", "stow_events", "snow_covered_hours", "max_snow_load_kn_m2",
        ):
            self.assertEqual(tr_rs[key], tr_py[key], msg=f"Mismatch on {key}")
            self.assertEqual(depth_rs[key], depth_py[key], msg=f"Depth mismatch on {key}")
        self.assertEqual(len(tr_rs["hourly_effective_factor"]), 8760)

        self.assertEqual(tr_rs["stow_events"], 24)
        self.assertEqual(tr_rs["stow_hours"], 72)
        self.assertGreater(tr_rs["wind_stow_loss_pct"], 0.0)
        self.assertGreater(flat_sn["snow_loss_pct"], steep_sn["snow_loss_pct"])
        self.assertGreater(flat_sn["snow_covered_hours"], steep_sn["snow_covered_hours"])
        self.assertGreater(flat_sn["max_snow_load_kn_m2"], 0.0)
        self.assertGreater(depth_rs["snow_loss_pct"], 0.0)

        for dis in ("0", "1"):
            with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": dis}):
                with self.assertRaises(ValueError):
                    simulate_wind_stow_and_snow(
                        latitude_deg=35.0, ghi=[500.0], dhi=[100.0], tamb=[20.0], wind_vel=[5.0],
                        v_stow_enter_ms=10.0, v_stow_exit_ms=15.0,
                    )
                with self.assertRaises(ValueError):
                    synthesize_bankable_tmy(
                        years=[2020], months=[1], days=[1], hours=[0],
                        ghi=[500.0], dhi=[600.0], tamb=[20.0], wind_vel=[3.0],
                    )


if __name__ == "__main__":
    unittest.main()
