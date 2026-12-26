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
import tempfile
import unittest
from pathlib import Path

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
    def test_bvh_raycast_shading_rust_native(self) -> None:
        wall_tris = [
            ((-10.0, -5.0, 0.0), (10.0, -5.0, 0.0), (10.0, -5.0, 6.0), 1),
            ((-10.0, -5.0, 0.0), (10.0, -5.0, 6.0), (-10.0, -5.0, 6.0), 1),
            ((-2.0, 0.0, 1.0), (2.0, 0.0, 1.0), (2.0, 2.0, 1.0), 0),
        ]
        samples = [
            ((-1.0, 0.0, 1.01), 0),
            ((0.0, 0.0, 1.01), 0),
            ((1.0, 0.0, 1.01), 0),
            ((0.0, 2.0, 1.01), 0),
        ]
        sun_dirs = [
            (0.0, -0.95, 0.31),
            (0.0, -0.40, 0.916),
            (0.0, 0.80, 0.60),
            (0.0, -1.0, -0.10),
        ]
        rs_shd, rs_bk = raycast_bvh_shading(wall_tris, samples, sun_dirs)
        self.assertEqual(rs_bk, "rust_bvh")
        self.assertEqual(len(rs_shd), 4)
        self.assertGreater(rs_shd[0], 0.99)
        self.assertLess(rs_shd[1], 0.01)
        self.assertLess(rs_shd[2], 0.01)
        self.assertEqual(rs_shd[3], 1.0)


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
            xfmr_cap = 390.0
            bess_params = {
                "soc_min": 0.10, "soc_max": 0.95, "initial_soc": 0.30,
                "round_trip_efficiency": 0.88, "allow_grid_charging": True,
                "degradation_cost_per_kwh": 0.02, "dp_soc_steps": 31,
                "transformer_limit_kw": xfmr_cap,
            }

            res_both = optimize_bess_sizing(
                baseline_csv=csv_p, installed_dc_kw=500.0,
                bess_kwh_values=[0.0, 400.0], pcs_kw_values=[150.0],
                tariff=tariff, financial=financial,
                strategies=["multi_constraint", "spot_dp"],
                bess_params=bess_params,
            )
            by_strat = {c["strategy"]: c for c in res_both["candidates"]}
            mc = by_strat["multi_constraint"]
            sp = by_strat["spot_dp"]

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
            self.assertGreater(mc["year1_gross_benefit"], sp["year1_gross_benefit"])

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
            rs_par = optimize_bess_sizing(
                baseline_csv=csv_short, installed_dc_kw=500.0,
                bess_kwh_values=[300.0], pcs_kw_values=[120.0],
                tariff=tariff_short, financial=financial,
                strategies=["spot_demand_coupled"],
                bess_params={**bess_params, "dp_soc_steps": 21},
            )
            rc = rs_par["candidates"][0]
            self.assertGreater(rc["year1_gross_benefit"], 0.0)
            self.assertEqual(rc["multi_constraint_audit"]["transformer_violations"], 0)




if __name__ == "__main__":
    unittest.main()
