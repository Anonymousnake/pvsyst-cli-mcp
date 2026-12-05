"""Unit & cross-backend parity tests for v0.25.0:
1. Pure-Rust 3D SAH-BVH ray-cast shading (raycast_bvh_shading_rs) vs Python parity
2. 8760h physical BVH pre-screening surrogate (prescreen_pv_candidates_bvh_rs + surrogate_mode='physics_bvh')
3. Pure-Rust zero-C-dep multi-constraint coupled 8760h BESS optimizer (multi_constraint / spot_demand_coupled):
   - Spot/TOU arbitrage + negative-price zero-export + cycling wear
   - Joint optimal monthly peak demand shaving (outperforms uncoupled spot_dp under demand charges)
   - Hard bidirectional transformer capacity cap (0 violations)
   - Hard ancillary power & SOC reserve bands (0 violations)
   - Exact Rust vs PVSYST_DISABLE_RUST=1 pure-Python parity
"""
from __future__ import annotations

import math
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pvsyst_auto import _accel
from pvsyst_auto.workflows._bvh_surrogate import (
    generate_clear_sky_meteo,
    prescreen_pv_candidates_bvh,
    raycast_bvh_shading,
    run_physics_bvh_batch_sweep,
)
from pvsyst_auto.workflows.bess_optimize import optimize_bess_sizing


def _write_synthetic_pv_load_csv(path: Path, n_hours: int = 8760) -> None:
    from datetime import datetime, timedelta
    lines = [
        "PVsyst simulated hourly results",
        "Synthetic C&I PV+Load",
        "date;GlobHor;T_Amb;E_Grid;E_User",
        ";W/m2;degC;kW;kW",
    ]
    t0 = datetime(1990, 1, 1, 0, 0)
    for h in range(n_hours):
        dt = t0 + timedelta(hours=h)
        day = h // 24
        hr = dt.hour
        solar = max(0.0, math.sin((hr - 6.0) / 12.0 * math.pi)) if 6 <= hr <= 18 else 0.0
        pv_kw = 420.0 * solar * (0.85 + 0.15 * math.sin(day / 365.0 * 2.0 * math.pi))
        if 17 <= hr <= 21:
            load_kw = 380.0 + (70.0 if (day % 7 == 2 and hr == 19) else 0.0)
        elif 8 <= hr <= 16:
            load_kw = 220.0
        else:
            load_kw = 110.0
        lines.append(f"{dt.strftime('%d/%m/%y %H:%M')};{solar * 900.0:.1f};22.0;{pv_kw:.3f};{load_kw:.3f}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class TestV025BvhAndMultiConstraintBess(unittest.TestCase):
    def _run_with_backend(self, disable_rust: bool, fn):
        with mock.patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1" if disable_rust else "0"}):
            return fn()

    def test_bvh_raycast_shading_rust_python_exact_parity(self) -> None:
        # Horizontal collector at z=1.0 with an east-west wall at y=-5.0 rising to z=6.0
        wall_tris = [
            ((-10.0, -5.0, 0.0), (10.0, -5.0, 0.0), (10.0, -5.0, 6.0), 1),
            ((-10.0, -5.0, 0.0), (10.0, -5.0, 6.0), (-10.0, -5.0, 6.0), 1),
            # Own panel triangle (obj_id=0) must be excluded from self-shading
            ((-2.0, 0.0, 1.0), (2.0, 0.0, 1.0), (2.0, 2.0, 1.0), 0),
        ]
        samples = [
            ((-1.0, 0.0, 1.01), 0),
            ((0.0, 0.0, 1.01), 0),
            ((1.0, 0.0, 1.01), 0),
            ((0.0, 2.0, 1.01), 0),
        ]
        # Low southern sun (blocked by wall), high southern sun (clears wall), northern sun (clear), night
        sun_dirs = [
            (0.0, -0.95, 0.31),
            (0.0, -0.40, 0.916),
            (0.0, 0.80, 0.60),
            (0.0, -1.0, -0.10),
        ]
        py_shd, py_bk = self._run_with_backend(True, lambda: raycast_bvh_shading(wall_tris, samples, sun_dirs))
        rs_shd, rs_bk = self._run_with_backend(False, lambda: raycast_bvh_shading(wall_tris, samples, sun_dirs))
        self.assertEqual(py_bk, "python_bvh")
        if _accel.get_rust_core() is not None:
            self.assertEqual(rs_bk, "rust_bvh")
        self.assertEqual(len(rs_shd), len(py_shd))
        for r_v, p_v in zip(rs_shd, py_shd):
            self.assertAlmostEqual(r_v, p_v, delta=1e-9)
        self.assertGreater(rs_shd[0], 0.99)   # low south sun blocked by wall
        self.assertLess(rs_shd[1], 0.01)      # high south sun clears wall
        self.assertLess(rs_shd[2], 0.01)      # north sun unobstructed
        self.assertEqual(rs_shd[3], 1.0)      # night

    def test_physics_bvh_prescreening_and_batch_sweep_integration(self) -> None:
        ghi, dhi, tamb = generate_clear_sky_meteo(35.0, n_hours=8760)
        # Compare tight pitch (high shading) vs wide pitch (low shading), and optimal tilt vs extreme tilt
        cands = [
            {"tilt_deg": 5.0, "pitch_m": 3.0, "collector_width_m": 2.3, "dc_kw": 1000.0},
            {"tilt_deg": 30.0, "pitch_m": 3.0, "collector_width_m": 2.3, "dc_kw": 1000.0},
            {"tilt_deg": 30.0, "pitch_m": 8.0, "collector_width_m": 2.3, "dc_kw": 1000.0},
            {"tilt_deg": 65.0, "pitch_m": 8.0, "collector_width_m": 2.3, "dc_kw": 1000.0},
            {"tilt_deg": 0.0, "pitch_m": 7.0, "collector_width_m": 2.3, "is_tracker": True, "backtracking": True, "dc_kw": 1000.0},
        ]
        rs_preds, rs_bk = self._run_with_backend(
            False, lambda: prescreen_pv_candidates_bvh(latitude_deg=35.0, candidates=cands, ghi_8760=ghi, dhi_8760=dhi, tamb_8760=tamb)
        )
        py_preds, py_bk = self._run_with_backend(
            True, lambda: prescreen_pv_candidates_bvh(latitude_deg=35.0, candidates=cands, ghi_8760=ghi, dhi_8760=dhi, tamb_8760=tamb)
        )
        self.assertEqual(py_bk, "python_bvh")
        if _accel.get_rust_core() is not None:
            self.assertEqual(rs_bk, "rust_bvh")
        # Wide pitch at 30 deg must beat tight pitch at 30 deg & extreme 65 deg tilt, and tracker beats fixed
        self.assertGreater(rs_preds[2]["E_Grid_pred_kwh"], rs_preds[1]["E_Grid_pred_kwh"])
        self.assertGreater(rs_preds[2]["E_Grid_pred_kwh"], rs_preds[3]["E_Grid_pred_kwh"])
        self.assertGreater(rs_preds[4]["E_Grid_pred_kwh"], rs_preds[2]["E_Grid_pred_kwh"])
        self.assertLess(rs_preds[2]["ShdBeamLoss_pred_pct"], rs_preds[1]["ShdBeamLoss_pred_pct"])
        # Python fallback agrees on the top-2 winner order
        rs_top2 = [r["scenario_index"] for r in sorted(rs_preds, key=lambda x: x["E_Grid_pred_kwh"], reverse=True)[:2]]
        py_top2 = [r["scenario_index"] for r in sorted(py_preds, key=lambda x: x["E_Grid_pred_kwh"], reverse=True)[:2]]
        self.assertEqual(rs_top2, py_top2)

        # Verify run_physics_bvh_batch_sweep routes Top-K to run_subset_fn and reports CLI savings
        with tempfile.TemporaryDirectory() as td:
            class _FakeCli:
                workspace = Path(td)
            expanded = [
                {"id": f"SIM_{i+1}", "parameters": {"tilt": t, "pitch": p}, "comment": f"t={t},p={p}"}
                for i, (t, p) in enumerate([(10, 3.5), (20, 4.5), (30, 8.0), (35, 8.5), (60, 4.0), (70, 3.5)])
            ]
            called_ids = []
            def _fake_subset(sub, tag):
                called_ids.extend([s["id"] for s in sub])
                return [{"id": s["id"], "values": {"E_Grid": 1500000.0 - abs(s["parameters"]["tilt"] - 32.0) * 5000.0 + s["parameters"]["pitch"] * 10000.0}} for s in sub]
            def _fake_rank(parsed, exp, sort_by, sort_descending):
                rows = sorted(parsed["scenarios"], key=lambda r: r["values"][sort_by], reverse=sort_descending)
                return {"ranked_scenarios": rows, "best_scenario": rows[0], "failed_scenarios": []}
            out = run_physics_bvh_batch_sweep(
                cli=_FakeCli(), proj="demo.PRJ", var="VC0", run_subset_fn=_fake_subset,
                expanded=expanded, sort_metric="E_Grid", sort_descending=True, surrogate_top_k=2,
                base_result={"status": "ready", "issues": []}, preflight_warnings=[], rank_fn=_fake_rank,
            )
            self.assertEqual(out["status"], "completed")
            self.assertTrue(out["native_consumption_verified"])
            self.assertEqual(len(called_ids), 2)
            self.assertEqual(out["surrogate_screening"]["surrogate_mode"], "physics_bvh")
            self.assertEqual(out["surrogate_screening"]["cli_calls_saved"], 4)

    def test_multi_constraint_coupled_bess_constraints_outperformance_and_parity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            csv_p = Path(td) / "ci_pv_load_8760.CSV"
            _write_synthetic_pv_load_csv(csv_p, n_hours=8760)
            # 24h spot profile with negative midday prices + high evening prices
            day_prices = [
                0.20, 0.18, 0.18, 0.18, 0.22, 0.30, 0.40, 0.55,
                0.45, 0.20, 0.05, -0.05, -0.08, -0.04, 0.10, 0.45,
                0.80, 1.25, 1.65, 1.85, 1.50, 0.95, 0.45, 0.25,
            ]
            prices_8760 = day_prices * 365
            tariff = {
                "mode": "spot",
                "spot_price": {
                    "prices": prices_8760,
                    "import_grid_fee": 0.15,
                    "curtail_on_negative_price": True,
                },
                "demand_charge": {
                    "billing_mode": "demand",
                    "demand_rate_per_kw_month": 55.0,
                },
            }
            financial = {
                "capex_per_kw": 3200.0,
                "battery_capex_per_kwh": 900.0,
                "opex_pct_capex": 1.5,
                "discount_rate_pct": 7.0,
                "project_life_years": 15,
                "revenue_stacking": {
                    "ancillary_reserve_kw": 20.0,
                    "ancillary_soc_reserve_pct": 5.0,
                    "ancillary_revenue_per_kw_year": 120.0,
                },
            }
            from pvsyst_auto._accel import get_rust_core as _grc
            xfmr_cap = 390.0
            bess_params = {
                "soc_min": 0.10, "soc_max": 0.95, "initial_soc": 0.30,
                "round_trip_efficiency": 0.88, "allow_grid_charging": True,
                "degradation_cost_per_kwh": 0.02, "dp_soc_steps": 31 if _grc() is not None else 21,
                "transformer_limit_kw": xfmr_cap,
            }

            # Compare multi_constraint vs uncoupled spot_dp on the exact same C&I tariff+demand+xfmr scenario
            res_both = self._run_with_backend(
                False,
                lambda: optimize_bess_sizing(
                    baseline_csv=csv_p, installed_dc_kw=500.0,
                    bess_kwh_values=[0.0, 400.0], pcs_kw_values=[150.0],
                    tariff=tariff, financial=financial,
                    strategies=["multi_constraint", "spot_dp"],
                    bess_params=bess_params,
                ),
            )
            by_strat = {c["strategy"]: c for c in res_both["candidates"]}
            mc = by_strat["multi_constraint"]
            sp = by_strat["spot_dp"]

            # 1. Hard constraint zero-violation audit
            audit = mc["multi_constraint_audit"]
            self.assertEqual(audit["transformer_violations"], 0)
            self.assertEqual(audit["bess_induced_transformer_violations"], 0)
            self.assertEqual(audit["soc_violations"], 0)
            self.assertLessEqual(audit["max_grid_import_kw"], xfmr_cap + 1e-3)
            self.assertLessEqual(audit["max_grid_export_kw"], xfmr_cap + 1e-3)
            self.assertGreaterEqual(mc["terminal_soc_kwh"], mc["initial_soc_kwh"] - 1e-3)
            self.assertEqual(len(audit["optimal_month_peak_caps_kw"]), 12)
            self.assertGreater(mc["negative_price_curtailed_kwh"], 0.0)
            self.assertGreater(mc["year1_demand_savings"], 0.0)

            # 2. Joint multi-constraint optimizer achieves strictly higher Year-1 gross benefit than uncoupled spot_dp
            self.assertGreater(mc["year1_gross_benefit"], sp["year1_gross_benefit"])

            # 3. Rust vs PVSYST_DISABLE_RUST=1 pure-Python exact numerical parity (on 10-day slice for speed)
            csv_short = Path(td) / "ci_short_240.CSV"
            _write_synthetic_pv_load_csv(csv_short, n_hours=240)
            tariff_short = {
                "mode": "tou",
                "tou_schedule": [
                    {"name": "valley", "hours": list(range(0, 8)), "import_rate": 0.30, "export_rate": 0.30},
                    {"name": "flat", "hours": list(range(8, 17)) + [22, 23], "import_rate": 0.65, "export_rate": 0.30},
                    {"name": "peak", "hours": [17, 18, 19, 20, 21], "import_rate": 1.45, "export_rate": 0.30},
                ],
                "demand_charge": {"billing_mode": "demand", "demand_rate_per_kw_month": 50.0},
            }
            rs_par = self._run_with_backend(
                False,
                lambda: optimize_bess_sizing(
                    baseline_csv=csv_short, installed_dc_kw=500.0,
                    bess_kwh_values=[300.0], pcs_kw_values=[120.0],
                    tariff=tariff_short, financial=financial,
                    strategies=["spot_demand_coupled"],
                    bess_params={**bess_params, "dp_soc_steps": 21},
                ),
            )
            py_par = self._run_with_backend(
                True,
                lambda: optimize_bess_sizing(
                    baseline_csv=csv_short, installed_dc_kw=500.0,
                    bess_kwh_values=[300.0], pcs_kw_values=[120.0],
                    tariff=tariff_short, financial=financial,
                    strategies=["spot_demand_coupled"],
                    bess_params={**bess_params, "dp_soc_steps": 21},
                ),
            )
            rc, pc = rs_par["candidates"][0], py_par["candidates"][0]
            self.assertAlmostEqual(rc["year1_gross_benefit"], pc["year1_gross_benefit"], delta=1e-2)
            self.assertAlmostEqual(rc["year1_demand_savings"], pc["year1_demand_savings"], delta=1e-2)
            self.assertEqual(rc["multi_constraint_audit"]["transformer_violations"], 0)
            self.assertEqual(pc["multi_constraint_audit"]["transformer_violations"], 0)

    def test_codex_r1_regressions_bvh_and_multi_bess(self) -> None:
        # 1. BVH vertical ray along upper AABB edge must hit consistently in Rust & Python
        tri = [((0.0, 0.0, 1.0), (1.0, 0.0, 1.0), (1.0, 1.0, 1.0), 1)]
        pts = [((1.0, 0.25, 0.0), 0)]
        dirs = [(0.0, 0.0, 1.0)]
        rs_h, _ = self._run_with_backend(False, lambda: raycast_bvh_shading(tri, pts, dirs))
        py_h, _ = self._run_with_backend(True, lambda: raycast_bvh_shading(tri, pts, dirs))
        self.assertEqual(rs_h, [1.0])
        self.assertEqual(py_h, [1.0])

        # 2. Overhead obstacle shading works identically in Rust and Python fallback (large canopy blocks winter 32 deg sun)
        obs = [((-50.0, -50.0, 3.0), (50.0, -50.0, 3.0), (50.0, 50.0, 3.0)), ((-50.0, -50.0, 3.0), (50.0, 50.0, 3.0), (-50.0, 50.0, 3.0))]
        ghi, dhi, tamb = generate_clear_sky_meteo(35.0, n_hours=48)
        c = [{"tilt_deg": 20.0, "pitch_m": 6.0, "collector_width_m": 2.3, "dc_kw": 100.0}]
        rs_o, _ = self._run_with_backend(False, lambda: prescreen_pv_candidates_bvh(latitude_deg=35.0, candidates=c, ghi_8760=ghi, dhi_8760=dhi, tamb_8760=tamb, obstacle_tris=obs))
        py_o, _ = self._run_with_backend(True, lambda: prescreen_pv_candidates_bvh(latitude_deg=35.0, candidates=c, ghi_8760=ghi, dhi_8760=dhi, tamb_8760=tamb, obstacle_tris=obs))
        self.assertGreater(rs_o[0]["ShdBeamLoss_pred_pct"], 80.0)
        self.assertGreater(py_o[0]["ShdBeamLoss_pred_pct"], 80.0)
        self.assertAlmostEqual(rs_o[0]["ShdBeamLoss_pred_pct"], py_o[0]["ShdBeamLoss_pred_pct"], delta=1e-3)

        # 3. Fixed-tilt Rust vs Python bit-level parity without obstacles (no candidate ranking flip)
        c_pair = [
            {"tilt_deg": 20.0, "pitch_m": 4.2, "collector_width_m": 2.3, "dc_kw": 1000.0},
            {"tilt_deg": 35.0, "pitch_m": 4.2, "collector_width_m": 2.3, "dc_kw": 1000.0},
        ]
        ghi_y, dhi_y, tamb_y = generate_clear_sky_meteo(35.0, n_hours=720)
        rs_p, _ = self._run_with_backend(False, lambda: prescreen_pv_candidates_bvh(latitude_deg=35.0, candidates=c_pair, ghi_8760=ghi_y, dhi_8760=dhi_y, tamb_8760=tamb_y))
        py_p, _ = self._run_with_backend(True, lambda: prescreen_pv_candidates_bvh(latitude_deg=35.0, candidates=c_pair, ghi_8760=ghi_y, dhi_8760=dhi_y, tamb_8760=tamb_y))
        for r_i, p_i in zip(rs_p, py_p):
            self.assertAlmostEqual(r_i["E_Grid_pred_kwh"], p_i["E_Grid_pred_kwh"], delta=1e-2)
            self.assertAlmostEqual(r_i["ShdBeamLoss_pred_pct"], p_i["ShdBeamLoss_pred_pct"], delta=1e-3)

        # 4. Partial weather arrays & unsupported sort_by rejected; GCR% and grid_limitation_kw distinguished
        with self.assertRaises(ValueError):
            prescreen_pv_candidates_bvh(latitude_deg=35.0, candidates=c, ghi_8760=ghi)
        with tempfile.TemporaryDirectory() as td:
            class _FakeCli:
                workspace = Path(td)
            with self.assertRaises(ValueError):
                run_physics_bvh_batch_sweep(
                    cli=_FakeCli(), proj="demo.PRJ", var="VC0", run_subset_fn=lambda s, t: [],
                    expanded=[{"id": "SIM_1", "parameters": {"gcr": 40.0}}, {"id": "SIM_2", "parameters": {"gcr": 80.0}}],
                    sort_metric="IL_Pmax", sort_descending=True, surrogate_top_k=1,
                    base_result={"status": "ready", "issues": []}, preflight_warnings=[], rank_fn=lambda *a, **k: {},
                )
            out_gcr = run_physics_bvh_batch_sweep(
                cli=_FakeCli(), proj="demo.PRJ", var="VC0",
                run_subset_fn=lambda s, t: [{"id": x["id"], "values": {"E_Grid": 1000.0}} for x in s],
                expanded=[{"id": "SIM_1", "parameters": {"plane_tilt": 30.0, "gcr": 35.0}}, {"id": "SIM_2", "parameters": {"plane_tilt": 30.0, "gcr": 80.0}}],
                sort_metric="E_Grid", sort_descending=True, surrogate_top_k=1,
                base_result={"status": "ready", "issues": []}, preflight_warnings=[],
                rank_fn=lambda p, e, sort_by, sort_descending: {"ranked_scenarios": p["scenarios"], "best_scenario": p["scenarios"][0], "failed_scenarios": []},
            )
            preds = out_gcr["surrogate_screening"]["surrogate_predictions"]
            self.assertGreater(preds[0]["E_Grid_pred_kwh"], preds[1]["E_Grid_pred_kwh"])

            out_gl = run_physics_bvh_batch_sweep(
                cli=_FakeCli(), proj="demo.PRJ", var="VC0",
                run_subset_fn=lambda s, t: [{"id": x["id"], "values": {"E_Grid": 1000.0}} for x in s],
                expanded=[{"id": "SIM_LOW", "parameters": {"grid_limitation_kw": 100.0}}, {"id": "SIM_HIGH", "parameters": {"grid_limitation_kw": 1000.0}}],
                sort_metric="E_Grid", sort_descending=True, surrogate_top_k=1,
                base_result={"status": "ready", "issues": []}, preflight_warnings=[],
                rank_fn=lambda p, e, sort_by, sort_descending: {"ranked_scenarios": p["scenarios"], "best_scenario": p["scenarios"][0], "failed_scenarios": []},
            )
            gl_preds = {p["scenario_index"]: p["E_Grid_pred_kwh"] for p in out_gl["surrogate_screening"]["surrogate_predictions"]}
            self.assertGreater(gl_preds[1], gl_preds[0])
            self.assertEqual(out_gl["best_scenario"]["id"], "SIM_HIGH")

        # 5. Infeasible ancillary SOC reserve rejected on both Rust & Python
        with tempfile.TemporaryDirectory() as td:
            csv_s = Path(td) / "short.CSV"
            _write_synthetic_pv_load_csv(csv_s, n_hours=48)
            for disable_rust in (False, True):
                with self.assertRaises(ValueError):
                    self._run_with_backend(
                        disable_rust,
                        lambda: optimize_bess_sizing(
                            baseline_csv=csv_s, installed_dc_kw=100.0, bess_kwh_values=[100.0], pcs_kw_values=[50.0],
                            tariff={"mode": "tou", "tou_schedule": [{"name": "flat", "hours": list(range(24)), "import_rate": 0.5, "export_rate": 0.3}]},
                            financial={"capex_per_kw": 3000.0, "battery_capex_per_kwh": 900.0, "revenue_stacking": {"ancillary_reserve_kw": 10.0, "ancillary_soc_reserve_pct": 40.0, "ancillary_revenue_per_kw_year": 100.0}},
                            strategies=["multi_constraint"],
                            bess_params={"soc_min": 0.20, "soc_max": 0.80, "dp_soc_steps": 15},
                        ),
                    )

    def test_codex_r2_coupled_bess_physics_and_constraints(self) -> None:
        from datetime import datetime, timedelta

        def _write_custom_csv(path: Path, rows: list[tuple[datetime, float, float]]) -> None:
            lines = [
                "PVsyst V8.1.7;Simulation;Hourly\n", "Project;Custom\n", "Variant;VC0\n",
                "date;E_Grid;E_User\n", ";kWh;kWh\n",
            ]
            for dt_i, pv_v, ld_v in rows:
                lines.append(f"{dt_i.strftime('%d/%m/%y %H:%M')};{pv_v:.4f};{ld_v:.4f}\n")
            path.write_text("".join(lines), encoding="utf-8")

        with tempfile.TemporaryDirectory() as td:
            # A. Zero phantom battery dumping when negative import + zero export & PV=load=0
            csv_zero = Path(td) / "zero.CSV"
            t0 = datetime(2025, 1, 1, 0, 0)
            _write_custom_csv(csv_zero, [(t0 + timedelta(hours=h), 0.0, 0.0) for h in range(8)])
            prices_neg = [-1.0, -1.0, -1.0, -1.0, -1.0, -1.0, -1.0, -1.0]
            for disable_rust in (False, True):
                res_z = self._run_with_backend(
                    disable_rust,
                    lambda: optimize_bess_sizing(
                        baseline_csv=csv_zero, installed_dc_kw=100.0,
                        bess_kwh_values=[100.0], pcs_kw_values=[50.0],
                        tariff={"mode": "spot", "spot_price": {"prices": prices_neg, "allow_negative_import": True, "curtail_on_negative_export": True}},
                        financial={"capex_per_kw": 3000.0, "battery_capex_per_kwh": 900.0},
                        strategies=["multi_constraint"],
                        bess_params={"soc_min": 0.0, "soc_max": 1.0, "initial_soc": 0.0, "round_trip_efficiency": 1.0, "allow_grid_charging": True, "dp_soc_steps": 11},
                    ),
                )
                c_z = res_z["best"]
                self.assertAlmostEqual(c_z["battery_discharge_kwh"], 0.0, delta=1e-6)
                self.assertAlmostEqual(c_z["negative_price_curtailed_kwh"], 0.0, delta=1e-6)

            # B. Cross-month hard transformer cap (Month 1 pre-charges to keep Month 2 <= 3 kW)
            csv_xm = Path(td) / "cross_month.CSV"
            rows_xm = [
                (datetime(2025, 1, 31, 22, 0), 0.0, 0.0),
                (datetime(2025, 1, 31, 23, 0), 0.0, 0.0),
                (datetime(2025, 2, 1, 0, 0), 0.0, 5.0),
                (datetime(2025, 2, 1, 1, 0), 0.0, 0.0),
            ]
            _write_custom_csv(csv_xm, rows_xm)
            for disable_rust in (False, True):
                res_xm = self._run_with_backend(
                    disable_rust,
                    lambda: optimize_bess_sizing(
                        baseline_csv=csv_xm, installed_dc_kw=10.0,
                        bess_kwh_values=[10.0], pcs_kw_values=[5.0],
                        tariff={"mode": "tou", "tou_schedule": [{"name": "flat", "hours": list(range(24)), "import_rate": 0.5, "export_rate": 0.0}]},
                        financial={"capex_per_kw": 3000.0, "battery_capex_per_kwh": 900.0},
                        strategies=["multi_constraint"],
                        bess_params={"soc_min": 0.0, "soc_max": 1.0, "initial_soc": 0.0, "round_trip_efficiency": 1.0, "allow_grid_charging": True, "transformer_limit_kw": 3.0, "dp_soc_steps": 11},
                    ),
                )
                self.assertEqual(res_xm["best"]["multi_constraint_audit"]["transformer_violations"], 0)
                self.assertLessEqual(res_xm["best"]["multi_constraint_audit"]["max_grid_import_kw"], 3.0 + 1e-4)

            # C. Cross-month cyclic SOC preservation (Month 1 preserves 5 kWh when Month 2 cannot recharge)
            csv_cyc = Path(td) / "cross_cyc.CSV"
            rows_cyc = [
                (datetime(2025, 1, 31, 23, 0), 0.0, 5.0),
                (datetime(2025, 2, 1, 0, 0), 0.0, 0.0),
            ]
            _write_custom_csv(csv_cyc, rows_cyc)
            for disable_rust in (False, True):
                res_cyc = self._run_with_backend(
                    disable_rust,
                    lambda: optimize_bess_sizing(
                        baseline_csv=csv_cyc, installed_dc_kw=10.0,
                        bess_kwh_values=[10.0], pcs_kw_values=[5.0],
                        tariff={"mode": "tou", "tou_schedule": [{"name": "flat", "hours": list(range(24)), "import_rate": 1.0, "export_rate": 0.0}]},
                        financial={"capex_per_kw": 3000.0, "battery_capex_per_kwh": 900.0},
                        strategies=["multi_constraint"],
                        bess_params={"soc_min": 0.0, "soc_max": 1.0, "initial_soc": 0.5, "round_trip_efficiency": 1.0, "allow_grid_charging": False, "dp_soc_steps": 11},
                    ),
                )
                self.assertGreaterEqual(res_cyc["best"]["terminal_soc_kwh"], 5.0 - 1e-4)

            # D. compare billing selects uncapped arbitrage when capacity charge is cheaper than demand charge
            csv_cmp = Path(td) / "compare.CSV"
            _write_custom_csv(csv_cmp, [(datetime(2025, 1, 1, h, 0), 0.0, 50.0) for h in range(24)])
            tou_cmp = [
                {"name": "cheap", "hours": list(range(6)), "import_rate": 0.1, "export_rate": 0.0},
                {"name": "exp", "hours": list(range(6, 24)), "import_rate": 0.5, "export_rate": 0.0},
            ]
            for disable_rust in (False, True):
                res_cmp = self._run_with_backend(
                    disable_rust,
                    lambda: optimize_bess_sizing(
                        baseline_csv=csv_cmp, installed_dc_kw=100.0,
                        bess_kwh_values=[100.0], pcs_kw_values=[50.0],
                        tariff={"mode": "tou", "tou_schedule": tou_cmp, "demand_charge": {"months": [1], "billing_mode": "compare", "demand_rate_per_kw_month": 15.0, "contract_capacity_kva": 50.0, "capacity_rate_per_kva_month": 1.0}},
                        financial={"capex_per_kw": 3000.0, "battery_capex_per_kwh": 900.0},
                        strategies=["multi_constraint"],
                        bess_params={"soc_min": 0.0, "soc_max": 1.0, "initial_soc": 0.0, "round_trip_efficiency": 1.0, "allow_grid_charging": True, "dp_soc_steps": 11},
                    ),
                )
                self.assertGreater(res_cmp["best"]["year1_gross_benefit"], 30.0)

            # E. Ancillary reserve does not credit unbacked revenue when transformer has zero headroom
            csv_anc = Path(td) / "anc_headroom.CSV"
            _write_custom_csv(csv_anc, [(datetime(2025, 1, 1, h, 0), 0.0, 75.0) for h in range(24)])
            for disable_rust in (False, True):
                res_anc = self._run_with_backend(
                    disable_rust,
                    lambda: optimize_bess_sizing(
                        baseline_csv=csv_anc, installed_dc_kw=100.0,
                        bess_kwh_values=[50.0], pcs_kw_values=[50.0],
                        tariff={"mode": "tou", "tou_schedule": [{"name": "flat", "hours": list(range(24)), "import_rate": 0.5, "export_rate": 0.0}]},
                        financial={"capex_per_kw": 3000.0, "battery_capex_per_kwh": 900.0, "revenue_stacking": {"ancillary_reserve_kw": 20.0, "ancillary_soc_reserve_pct": 10.0, "ancillary_revenue_per_kw_year": 100.0}},
                        strategies=["multi_constraint"],
                        bess_params={"soc_min": 0.0, "soc_max": 1.0, "initial_soc": 0.5, "round_trip_efficiency": 1.0, "allow_grid_charging": True, "transformer_limit_kw": 75.0, "dp_soc_steps": 11},
                    ),
                )
                rs_stack = res_anc["best"].get("revenue_stacking") or {}
                self.assertAlmostEqual(float(rs_stack.get("total_ancillary_revenue") or 0.0), 0.0, delta=1e-4)


if __name__ == "__main__":
    unittest.main()
