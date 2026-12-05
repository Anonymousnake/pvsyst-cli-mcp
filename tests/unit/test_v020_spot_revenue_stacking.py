"""Unit tests for v0.20.0 spot-price dynamic DP BESS dispatch and multi-layer revenue stacking."""
from __future__ import annotations

from array import array
import math
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import openpyxl

from pvsyst_auto._accel import get_rust_core
from pvsyst_auto.engineering._revenue_stacking import (
    build_revenue_stacking_schedule,
    compute_ppa_cfd_year1_delta,
    load_spot_price_series,
    validate_revenue_stacking_config,
    validate_spot_price_config,
)
from pvsyst_auto.engineering.economics import evaluate_economics
from pvsyst_auto.workflows._bess_spot import (
    build_bess_candidate_stacking,
    dispatch_spot_dp_py,
    simulate_spot_dp_dispatch,
    sweep_spot_bess_batch_opt,
)
from pvsyst_auto.workflows.bess_dispatch import compute_demand_charge_savings, validate_bess_params
from pvsyst_auto.workflows.bess_optimize import optimize_bess_sizing
from pvsyst_auto.workflows.preview_html import generate_interactive_preview_html
from pvsyst_auto.workflows.report import generate_report


def _write_synthetic_sfi_csv(path: Path, n_days: int = 365, *, with_load: bool = True, with_clipping: bool = False) -> Path:
    """Create a realistic hourly PVsyst SFI CSV (8760h or shorter)."""
    cols = ["date", "E_Grid", "GlobInc"]
    units = ["", "kW", "W/m2"]
    if with_load:
        cols.extend(["E_User", "E_Solar", "EFrGrid", "EToGrid"])
        units.extend(["kW", "kW", "kW", "kW"])
    if with_clipping:
        cols.append("IL_Pmax")
        units.append("kW")
    lines = [
        "PVsyst Simulated Data",
        "Project;SpotTest",
        "",
        ";".join(cols),
        ";".join(units),
    ]
    from datetime import datetime, timedelta
    t0 = datetime(2025, 1, 1, 0, 0)
    for step in range(n_days * 24):
        dt = t0 + timedelta(hours=step)
        hr = dt.hour
        doy = dt.timetuple().tm_yday
        season = 0.75 + 0.25 * math.sin(2.0 * math.pi * (doy - 80) / 365.0)
        pv = max(0.0, 500.0 * season * math.sin(math.pi * (hr - 6) / 12.0)) if 6 <= hr <= 18 else 0.0
        ghi = pv * 1.8
        row = [dt.strftime("%d/%m/%y %H:%M"), f"{pv:.3f}", f"{ghi:.2f}"]
        if with_load:
            load = 180.0 + (120.0 if 9 <= hr <= 20 else 20.0)
            esol = min(pv, load)
            efr = max(0.0, load - esol)
            eto = max(0.0, pv - esol)
            row.extend([f"{load:.3f}", f"{esol:.3f}", f"{efr:.3f}", f"{eto:.3f}"])
        if with_clipping:
            clip = max(0.0, (pv - 380.0) * 0.4)
            row.append(f"{clip:.3f}")
        lines.append(";".join(row))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _build_spot_prices(n_hours: int, *, include_negative: bool = True) -> list[float]:
    """Synthetic realistic duck-curve spot prices (CNY/kWh) with midday negative hours and evening peaks."""
    out: list[float] = []
    for i in range(n_hours):
        hr = i % 24
        if include_negative and 11 <= hr <= 13:
            p = -0.12
        elif 10 <= hr <= 15:
            p = 0.08
        elif 18 <= hr <= 21:
            p = 0.95
        elif 0 <= hr <= 5:
            p = 0.22
        else:
            p = 0.45
        out.append(p)
    return out


def _make_series(n_hours: int = 168, *, include_negative: bool = True, has_load: bool = True, with_clipping: bool = False) -> dict:
    months = array("B", [(1 + (i // (24 * 30)) % 12) for i in range(n_hours)])
    hours = array("B", [i % 24 for i in range(n_hours)])
    pv_kw = array("d", [max(0.0, 400.0 * math.sin(math.pi * ((i % 24) - 6) / 12.0)) if 6 <= (i % 24) <= 18 else 0.0 for i in range(n_hours)])
    clipped_kw = array("d", [(max(0.0, pv_kw[i] - 300.0) * 0.5) if with_clipping else 0.0 for i in range(n_hours)])
    load_kw = array("d", [(220.0 if 8 <= (i % 24) <= 21 else 100.0) if has_load else 0.0 for i in range(n_hours)])
    raw_p = _build_spot_prices(n_hours, include_negative=include_negative)
    imp_rates = array("d", [max(0.0, p + 0.15) for p in raw_p])
    exp_rates = array("d", raw_p)
    base_peaks = [0.0] * 13
    for m, ld in zip(months, load_kw):
        if ld > base_peaks[m]:
            base_peaks[m] = ld
    return {
        "rows": n_hours,
        "dt_hours": 1.0,
        "has_load": has_load,
        "has_clipping_col": with_clipping,
        "months": months,
        "hours": hours,
        "pv_kw": pv_kw,
        "clipped_kw": clipped_kw,
        "load_kw": load_kw,
        "imp_rates": imp_rates,
        "exp_rates": exp_rates,
        "base_month_peaks": base_peaks,
        "max_load": max(load_kw) if load_kw else 0.0,
        "y1_energy_kwh": sum(pv_kw),
    }


class TestV020SpotAndRevenueStacking(unittest.TestCase):
    def test_rust_vs_python_parity_ac_dc_and_rolling(self) -> None:
        rust_mod = get_rust_core()
        if rust_mod is None or not hasattr(rust_mod, "dispatch_spot_dp_rs"):
            self.skipTest("Rust _core_rs spot_dp not compiled in this environment")

        series = _make_series(168, include_negative=True, has_load=True, with_clipping=True)
        tariff = {
            "mode": "spot",
            "feed_in_tariff": 0.0,
            "import_tariff": 0.0,
            "self_consumption_ratio": None,
            "tou_schedule": [],
            "spot_price": validate_spot_price_config({"prices": list(series["exp_rates"]), "curtail_on_negative_export": True}),
            "demand_charge": {"billing_mode": "demand", "demand_rate_per_kw_month": 35.0, "months": frozenset(range(1, 13))},
        }
        stack_cfg = validate_revenue_stacking_config({
            "capacity_lease_per_kw_year": 200.0,
            "ancillary_rate_per_kw_year": 180.0,
            "ancillary_reserve_kw": 40.0,
            "ancillary_soc_reserve_pct": 10.0,
            "ppa_cfd": {"mode": "two_way_cfd", "strike_price": 0.42, "term_years": 12, "covered_share": 0.8, "settle_negative_hours": False},
        }, life=25)

        for coupling in ("ac_coupled", "analytical_dc_coupled"):
            for strat in ("spot_dp", "spot_rolling"):
                bp = validate_bess_params({
                    "coupling": coupling,
                    "degradation_cost_per_kwh": 0.08,
                    "dp_soc_steps": 31,
                    "rolling_horizon_hours": 24,
                    "rolling_step_hours": 6,
                    "inverter_ac_limit_kw": 350.0 if coupling == "analytical_dc_coupled" else None,
                })
                res_rs = simulate_spot_dp_dispatch(
                    series=series, bess_kwh=800.0, pcs_kw=250.0, strategy=strat,
                    tariff=tariff, bess_params=bp, compute_demand_charge_savings=compute_demand_charge_savings,
                    stack_cfg=stack_cfg, return_series=True,
                )
                with patch("pvsyst_auto.workflows._bess_spot.get_rust_core", return_value=None):
                    res_py = simulate_spot_dp_dispatch(
                        series=series, bess_kwh=800.0, pcs_kw=250.0, strategy=strat,
                        tariff=tariff, bess_params=bp, compute_demand_charge_savings=compute_demand_charge_savings,
                        stack_cfg=stack_cfg, return_series=True,
                    )
                self.assertEqual(res_rs["backend"], "rust")
                self.assertEqual(res_py["backend"], "python")
                for key in (
                    "year1_energy_kwh", "year1_energy_benefit", "year1_post_cfd_energy_benefit",
                    "year1_demand_savings", "year1_gross_benefit", "cycling_shadow_cost",
                    "battery_charge_kwh", "battery_discharge_kwh", "grid_to_bat_kwh",
                    "negative_price_curtailed_kwh", "negative_price_avoided_loss",
                    "clipping_recovered_kwh", "initial_soc_kwh", "terminal_soc_kwh",
                ):
                    self.assertAlmostEqual(
                        res_rs[key], res_py[key], places=6,
                        msg=f"Parity mismatch on {coupling}/{strat}/{key}: rs={res_rs[key]} vs py={res_py[key]}",
                    )
                self.assertEqual(res_rs["ppa_cfd_year1"], res_py["ppa_cfd_year1"])

    def test_perfect_foresight_bounds_rolling_and_wear_reduces_cycles(self) -> None:
        series = _make_series(168, include_negative=True, has_load=False)
        tariff = {
            "mode": "spot", "feed_in_tariff": 0.0, "import_tariff": 0.0,
            "self_consumption_ratio": None, "tou_schedule": [],
            "spot_price": validate_spot_price_config({"prices": list(series["exp_rates"]), "curtail_on_negative_export": True}),
            "demand_charge": None,
        }
        bp_low_wear = validate_bess_params({"degradation_cost_per_kwh": 0.0, "dp_soc_steps": 31, "rolling_horizon_hours": 24, "rolling_step_hours": 6})
        bp_high_wear = validate_bess_params({"degradation_cost_per_kwh": 0.65, "dp_soc_steps": 31})

        pf = simulate_spot_dp_dispatch(
            series=series, bess_kwh=1000.0, pcs_kw=250.0, strategy="spot_dp",
            tariff=tariff, bess_params=bp_low_wear, compute_demand_charge_savings=compute_demand_charge_savings,
        )
        rh = simulate_spot_dp_dispatch(
            series=series, bess_kwh=1000.0, pcs_kw=250.0, strategy="spot_rolling",
            tariff=tariff, bess_params=bp_low_wear, compute_demand_charge_savings=compute_demand_charge_savings,
        )
        hw = simulate_spot_dp_dispatch(
            series=series, bess_kwh=1000.0, pcs_kw=250.0, strategy="spot_dp",
            tariff=tariff, bess_params=bp_high_wear, compute_demand_charge_savings=compute_demand_charge_savings,
        )
        self.assertAlmostEqual(pf["terminal_soc_kwh"], pf["initial_soc_kwh"], places=6)
        self.assertAlmostEqual(rh["terminal_soc_kwh"], rh["initial_soc_kwh"], places=6)
        self.assertGreaterEqual(pf["year1_energy_benefit"], rh["year1_energy_benefit"] - 1e-6)
        self.assertLess(hw["equivalent_full_cycles"], pf["equivalent_full_cycles"])
        self.assertGreater(pf["negative_price_curtailed_kwh"], 0.0)
        self.assertGreater(pf["negative_price_avoided_loss"], 0.0)

    def test_spot_csv_loader_mwh_and_cfd_merchant_tail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "spot_mwh.csv"
            p.write_text("hour,spot_price\n0,-50.0\n1,120.0\n2,600.0\n3,300.0\n", encoding="utf-8")
            cfg = validate_spot_price_config({
                "csv_path": str(p), "price_unit": "per_mwh", "grid_fee_per_kwh": 0.10, "curtail_on_negative_export": True,
            })
            imp, exp, stats = load_spot_price_series(cfg, n_rows=4)
            self.assertAlmostEqual(exp[0], -0.05, places=6)
            self.assertAlmostEqual(imp[0], 0.05, places=6)
            self.assertAlmostEqual(exp[2], 0.60, places=6)
            self.assertEqual(stats["negative_export_steps"], 1)

        stack_cfg = validate_revenue_stacking_config({
            "capacity_lease_per_kw_year": 300.0,
            "capacity_term_years": 10,
            "ancillary_rate_per_kw_year": 250.0,
            "ancillary_reserve_kw": 50.0,
            "ancillary_soc_reserve_pct": 10.0,
            "ppa_cfd": {"mode": "two_way_cfd", "strike_price": 0.45, "term_years": 15, "covered_share": 1.0, "settle_negative_hours": False},
        }, life=25)
        cfd = compute_ppa_cfd_year1_delta([100.0, 100.0, 100.0], [-0.10, 0.20, 0.60], stack_cfg["ppa_cfd"])
        # Hour 0 negative is suspended (0 delta), Hour 1 gets +25, Hour 2 pays back -15 => net +10
        self.assertAlmostEqual(cfd["ppa_cfd_settlement_delta"], 10.0, places=6)

        plan = build_revenue_stacking_schedule(
            stack_cfg=stack_cfg, life=25, pcs_kw=200.0, bess_kwh=400.0,
            installed_dc_kw=500.0, year1_cfd_delta=10000.0,
        )
        self.assertEqual(plan["schedule"][0]["capacity_revenue"], 60000.0)
        self.assertEqual(plan["schedule"][9]["capacity_revenue"], 60000.0)
        self.assertEqual(plan["schedule"][10]["capacity_revenue"], 0.0)  # expired after yr 10
        self.assertTrue(plan["schedule"][14]["ppa_active"])
        self.assertFalse(plan["schedule"][15]["ppa_active"])  # merchant tail from yr 16
        self.assertEqual(plan["schedule"][15]["ppa_cfd_delta"], 0.0)

    def test_end_to_end_optimizer_economics_excel_html_and_mc_parity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "Results").mkdir()
            (ws / "UserHourly").mkdir()
            pv_csv = _write_synthetic_sfi_csv(ws / "Results" / "spot_base.csv", n_days=365, with_load=True)
            prices = _build_spot_prices(8760, include_negative=True)
            spot_csv = ws / "UserHourly" / "spot_8760.csv"
            spot_csv.write_text("hour,spot_price\n" + "\n".join(f"{i},{p:.4f}" for i, p in enumerate(prices)) + "\n", encoding="utf-8")

            tariff = {
                "mode": "spot",
                "spot_price": {"csv_name": "spot_8760.csv", "grid_fee_per_kwh": 0.15, "curtail_on_negative_export": True},
                "demand_charge": {"billing_mode": "demand", "demand_rate_per_kw_month": 32.0},
            }
            financial = {
                "currency": "CNY",
                "project_life_years": 25,
                "discount_rate_pct": 6.0,
                "capex_per_kw": 3200.0,
                "battery_capex_per_kwh": 800.0,
                "opex_pct_capex": 1.5,
                "revenue_stacking": {
                    "capacity_lease_per_kw_year": 260.0,
                    "capacity_term_years": 15,
                    "ancillary_rate_per_kw_year": 180.0,
                    "ancillary_reserve_kw": 30.0,
                    "ancillary_soc_reserve_pct": 10.0,
                    "ppa_cfd": {"mode": "floor_collar", "floor_price": 0.25, "cap_price": 0.70, "term_years": 12, "covered_share": 0.7},
                },
            }

            # 1) Stage-2 guard for spot_dp
            with self.assertRaisesRegex(ValueError, "static TOU"):
                optimize_bess_sizing(
                    workspace=ws, baseline_csv="spot_base.csv", installed_dc_kw=500.0,
                    bess_kwh_values=[0, 400], pcs_kw_values=[200], strategies=["spot_dp"],
                    tariff=tariff, financial=financial, verify_top_k=1,
                )

            # 2) Full 8760h spot DP + rolling sweep
            is_py_only = os.environ.get("PVSYST_DISABLE_RUST", "").strip().lower() in ("1", "true", "yes")
            opt = optimize_bess_sizing(
                workspace=ws, baseline_csv="spot_base.csv", installed_dc_kw=500.0,
                bess_kwh_values=[0, 800] if is_py_only else [0, 400, 800], pcs_kw_values=[200],
                strategies=["spot_dp", "spot_rolling"],
                tariff=tariff, financial=financial,
                bess_params={"degradation_cost_per_kwh": 0.05, "dp_soc_steps": 11 if is_py_only else 21, "rolling_horizon_hours": 24, "rolling_step_hours": 6},
            )
            self.assertEqual(opt["status"], "completed")
            self.assertIn("spot_price_summary", opt)
            self.assertIn("spot_dispatch_telemetry", opt)
            self.assertEqual(len(opt["spot_dispatch_telemetry"]["bess_power_kw"]), 8760)
            self.assertIn("revenue_stacking", opt["best"])

            # 3) evaluate_economics with mode="spot", revenue_stacking, and Monte-Carlo (Rust vs Python parity)
            mc = {"enabled": True, "trials": 300, "seed": 123}
            econ_rs = evaluate_economics(
                workspace=ws,
                scenarios=[{"label": "Spot_PV_BESS", "csv_name": "spot_base.csv", "installed_dc_kw": 500.0, "battery_kwh": 800.0, "pcs_kw": 200.0}],
                tariff=tariff, financial=financial, monte_carlo=mc,
            )
            with patch("pvsyst_auto.engineering._monte_carlo.get_rust_core", return_value=None):
                econ_py = evaluate_economics(
                    workspace=ws,
                    scenarios=[{"label": "Spot_PV_BESS", "csv_name": "spot_base.csv", "installed_dc_kw": 500.0, "battery_kwh": 800.0, "pcs_kw": 200.0}],
                    tariff=tariff, financial=financial, monte_carlo=mc,
                )
            self.assertEqual(econ_rs["tariff_mode"], "spot")
            sc_rs = econ_rs["scenarios"][0]
            sc_py = econ_py["scenarios"][0]
            self.assertIn("revenue_stacking", sc_rs)
            self.assertIn("spot_price_summary", sc_rs["settlement"])
            self.assertAlmostEqual(sc_rs["monte_carlo"]["metrics"]["npv"]["p50"], sc_py["monte_carlo"]["metrics"]["npv"]["p50"], places=2)

            # 4) Real generate_report -> Bankable Excel Sheet 9 + Offline HTML Spot & BESS tab
            rep_ok = generate_report(
                workspace=ws,
                scenarios=[{"label": "Spot_PV_BESS", "csv_name": "spot_base.csv", "installed_dc_kw": 500.0, "battery_kwh": 800.0, "pcs_kw": 200.0}],
                tariff=tariff, financial=financial, bess_optimization=opt,
                title="Spot Test", output_name="spot_report.html", excel_output_name="spot_report.xlsx",
                interactive_3d_name="spot_preview.html", language="en", overwrite=True,
            )
            wb = openpyxl.load_workbook(rep_ok["excel_report_path"], data_only=False)
            self.assertIn("Spot_Revenue_Stacking", wb.sheetnames)
            ws_spot = wb["Spot_Revenue_Stacking"]
            formulas = [c.value for row in ws_spot.iter_rows() for c in row if isinstance(c.value, str) and c.value.startswith("=")]
            self.assertTrue(any(f.startswith("=SUM(") for f in formulas))
            self.assertTrue(any("+C" in f and "+D" in f for f in formulas))
            vals_ok = [c.value for row in ws_spot.iter_rows() for c in row]
            self.assertIn(52000.0, vals_ok)  # 200 kW * 260 CNY/kW-yr capacity lease
            self.assertIn(5400.0, vals_ok)   # 30 kW * 180 CNY/kW-yr ancillary reserve
            # Verify Sheet 2 Cashflow Column D links live to Sheet 9 E6!
            ws_cf = wb.worksheets[1]
            self.assertIn("Spot_Revenue_Stacking", str(ws_cf["D14"].value))
            # Verify Year-1 headline gross benefit includes stacked revenue
            sc_y1_gross = sc_rs["financials"]["year1_gross_benefit"]
            self.assertAlmostEqual(sc_y1_gross, sc_rs["financials"]["cashflow_schedule"][0]["gross_benefit"], places=2)

            rep_blk = generate_report(
                workspace=ws,
                scenarios=[{"label": "Spot_PV_BESS", "csv_name": "spot_base.csv", "installed_dc_kw": 500.0, "battery_kwh": 800.0, "pcs_kw": 200.0}],
                tariff=tariff, financial=financial, bess_optimization=opt,
                title="Spot Blocked", output_name="spot_blocked.html", excel_output_name="spot_blocked.xlsx",
                language="en", overwrite=True,
                verification_gate={"confidence_tier": "blocked_diagnostic_only"},
            )
            wb_b = openpyxl.load_workbook(rep_blk["excel_report_path"], data_only=False)
            vals_b = [c.value for row in wb_b["Spot_Revenue_Stacking"].iter_rows() for c in row]
            self.assertIn("BLOCKED", vals_b)

            # 5) Offline HTML preview with Spot & BESS tab (generated directly by generate_report!)
            html_txt = Path(rep_ok["interactive_3d_preview_path"]).read_text(encoding="utf-8")
            self.assertIn("tabSpot", html_txt)
            self.assertIn("renderSpot", html_txt)
            self.assertNotIn("<script src=", html_txt)
            self.assertNotIn("innerHTML", html_txt)

    def test_r1_security_physics_hedge_and_guards(self) -> None:
        from pvsyst_auto.api.schemas_economics import EconomicsTariffConfig

        # P1-1: MCP schema rejects spot_price.csv_path
        with self.assertRaisesRegex(ValueError, "csv_path"):
            EconomicsTariffConfig(mode="spot", spot_price={"csv_path": "/etc/passwd"})

        # P1-5: DC-coupled inverter AC limit enforced even in idle / zero-BESS
        s_dc = _make_series(24, include_negative=False, has_load=False, with_clipping=False)
        tar_dc = {
            "mode": "spot", "feed_in_tariff": 0.0, "import_tariff": 0.0,
            "self_consumption_ratio": None, "tou_schedule": [],
            "spot_price": validate_spot_price_config({"prices": [0.5] * 24, "curtail_on_negative_export": False}),
            "demand_charge": None,
        }
        bp_dc = validate_bess_params({"coupling": "analytical_dc_coupled", "inverter_ac_limit_kw": 100.0, "dp_soc_steps": 21})
        idle_dc = simulate_spot_dp_dispatch(
            series=s_dc, bess_kwh=0.0, pcs_kw=0.0, strategy="spot_dp",
            tariff=tar_dc, bess_params=bp_dc, compute_demand_charge_savings=compute_demand_charge_savings,
        )
        # Peak PV is 400 kW across 12 daytime hours; with 100 kW inverter limit, total AC export <= 13*100 kWh
        self.assertLessEqual(idle_dc["actual_export_kwh"], 1300.0 + 1e-6)
        self.assertGreater(idle_dc["baseline_clipped_kwh"], 0.0)

        # P1-8: Exact Two-Way CfD hedge cancellation across tariff escalation & Monte-Carlo tariff volatility
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / "Results").mkdir()
            (ws / "UserHourly").mkdir()
            _write_synthetic_sfi_csv(ws / "Results" / "cfd_base.csv", n_days=365, with_load=False)
            (ws / "UserHourly" / "flat30.csv").write_text("hour,spot_price\n" + "\n".join(f"{i},0.30" for i in range(8760)) + "\n", encoding="utf-8")
            ec = evaluate_economics(
                workspace=ws,
                scenarios=[{"label": "FullHedge", "csv_name": "cfd_base.csv", "installed_dc_kw": 500.0}],
                tariff={"mode": "spot", "spot_price": {"csv_name": "flat30.csv"}},
                financial={
                    "currency": "USD", "project_life_years": 5, "discount_rate_pct": 5.0,
                    "first_year_degradation_pct": 0.0, "annual_degradation_pct": 0.0,
                    "tariff_escalation_pct": 10.0, "capex_per_kw": 1000.0,
                    "revenue_stacking": {"ppa_cfd": {"mode": "two_way_cfd", "strike_price": 0.40, "term_years": 5, "covered_share": 1.0, "escalation_pct": 0.0}},
                },
                monte_carlo={"enabled": True, "trials": 200, "seed": 7, "yield_std_pct": 0.0, "capex_std_pct": 0.0, "tariff_std_pct": 25.0, "opex_std_pct": 0.0, "degradation_std_pp": 0.0, "discount_rate_std_pp": 0.0},
            )
            sched = ec["scenarios"][0]["financials"]["cashflow_schedule"]
            # With 0% deg, 0% PPA esc, 100% covered two-way CfD, Year 1..5 gross benefit MUST stay constant despite 10% tariff_esc!
            self.assertAlmostEqual(sched[0]["gross_benefit"], sched[4]["gross_benefit"], places=2)
            # And Monte-Carlo NPV std under 25% tariff volatility alone MUST be ~0 (exact hedge cancellation!)
            self.assertAlmostEqual(ec["scenarios"][0]["monte_carlo"]["metrics"]["npv"]["std"], 0.0, places=2)

            # P1-4: Spot mode rejects annual_yield_kwh summary input
            with self.assertRaisesRegex(ValueError, "hourly"):
                evaluate_economics(
                    workspace=ws,
                    scenarios=[{"label": "Bad", "annual_yield_kwh": 500000.0, "installed_dc_kw": 500.0}],
                    tariff={"mode": "spot", "spot_price": {"csv_name": "flat30.csv"}},
                    financial={"capex_per_kw": 1000.0},
                )

            # P2-2: Coarse grid exceeding single-step BESS capability raises ValueError
            with self.assertRaisesRegex(ValueError, "dp_soc_steps"):
                simulate_spot_dp_dispatch(
                    series=s_dc, bess_kwh=100.0, pcs_kw=5.0, strategy="spot_dp",
                    tariff=tar_dc, bess_params=validate_bess_params({"soc_min": 0.0, "soc_max": 1.0, "dp_soc_steps": 11}),
                    compute_demand_charge_savings=compute_demand_charge_savings,
                )

            # P2-5: Malformed spot_dispatch telemetry is safely omitted without aborting HTML generation
            prev = generate_interactive_preview_html(
                workspace=ws, output_name="bad_spot_tel.html", title="Safe HTML",
                spot_dispatch={"exp_rates": [0.1, float("nan")], "dt_hours": 1.0},
            )
            self.assertIn('"spot":null', Path(prev["preview_html_path"]).read_text(encoding="utf-8"))

            # R2 P1-5: Malformed first timestamp in timestamp column is rejected (no silent bypass)
            bad_ts = ws / "UserHourly" / "bad_ts.csv"
            bad_ts.write_text("datetime,spot_price\nBAD,0.30\n2025-01-01 01:00,0.40\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unparseable timestamp"):
                load_spot_price_series(validate_spot_price_config({"csv_name": "bad_ts.csv"}), n_rows=2, workspace=ws)

            # R2 P1-1: Short 5-step rolling-horizon strictly preserves terminal SOC == initial SOC
            s5 = _make_series(5, include_negative=False, has_load=False)
            tar5 = {
                "mode": "spot", "feed_in_tariff": 0.0, "import_tariff": 0.0,
                "self_consumption_ratio": None, "tou_schedule": [],
                "spot_price": validate_spot_price_config({"prices": [0.1, 0.9, 0.1, 0.9, 0.1], "curtail_on_negative_export": False}),
                "demand_charge": None,
            }
            r5 = simulate_spot_dp_dispatch(
                series=s5, bess_kwh=100.0, pcs_kw=25.0, strategy="spot_rolling",
                tariff=tar5, bess_params=validate_bess_params({"soc_min": 0.1, "soc_max": 0.9, "initial_soc": 0.5, "dp_soc_steps": 21, "rolling_horizon_hours": 4, "rolling_step_hours": 2}),
                compute_demand_charge_savings=compute_demand_charge_savings,
            )
            self.assertAlmostEqual(r5["terminal_soc_kwh"], r5["initial_soc_kwh"], places=6)

            # R2 P2-1: Zero-PCS fast path preserves clamped initial SOC (53 kWh, not 10 kWh e_min)
            r0 = simulate_spot_dp_dispatch(
                series=s5, bess_kwh=100.0, pcs_kw=0.0, strategy="spot_dp",
                tariff=tar5, bess_params=validate_bess_params({"soc_min": 0.1, "soc_max": 0.9, "initial_soc": 0.53}),
                compute_demand_charge_savings=compute_demand_charge_savings,
            )
            self.assertAlmostEqual(r0["initial_soc_kwh"], 53.0, places=6)
            self.assertAlmostEqual(r0["terminal_soc_kwh"], 53.0, places=6)

            # R2 P2-3: capacity_degrades_with_soh without SOH schedule raises ValueError
            with self.assertRaisesRegex(ValueError, "bess_augmentation"):
                build_revenue_stacking_schedule(
                    stack_cfg=validate_revenue_stacking_config({"capacity_lease_per_kw_year": 100.0, "capacity_degrades_with_soh": True}, life=10),
                    life=10, pcs_kw=100.0, bess_kwh=200.0, bess_soh_by_year=None,
                )

            # R2 P1-3: TOU + CfD uses exact per-period realized TOU export rate (not flat feed_in_tariff)
            tou_res = evaluate_economics(
                workspace=ws,
                scenarios=[{"label": "TOU_CfD", "csv_name": "cfd_base.csv", "installed_dc_kw": 500.0}],
                tariff={
                    "mode": "tou",
                    "feed_in_tariff": 0.99,  # intentionally bogus flat rate to verify it is NOT used
                    "tou_schedule": [
                        {"label": "off_peak", "hours": list(range(0, 12)), "import_rate": 0.30, "export_rate": 0.10},
                        {"label": "peak", "hours": list(range(12, 24)), "import_rate": 0.80, "export_rate": 0.40},
                    ],
                },
                financial={
                    "capex_total": 100000.0,
                    "project_life_years": 5,
                    "discount_rate_pct": 6.0,
                    "first_year_degradation_pct": 0.0,
                    "annual_degradation_pct": 0.0,
                    "revenue_stacking": {
                        "ppa_cfd": {"mode": "two_way_cfd", "strike_price": 0.50, "covered_share": 1.0, "term_years": 5},
                    },
                },
            )
            tou_plan = tou_res["scenarios"][0]["revenue_stacking"]
            # Realized TOU export rate is between 0.10 and 0.40 < strike 0.50 -> positive CfD top-up (flat 0.99 would be negative!)
            self.assertGreater(tou_plan["year1_ppa_cfd_delta"], 0.0)

            # R2 P1-2: Independent ancillary and CfD expiry years produce distinct multi-regime cashflow transitions
            s_mr = _make_series(24, include_negative=False, has_load=False)
            tar_mr = {
                "mode": "spot", "feed_in_tariff": 0.0, "import_tariff": 0.0,
                "self_consumption_ratio": None, "tou_schedule": [],
                "spot_price": validate_spot_price_config({"prices": [0.05 if 10 <= h <= 14 else 0.70 for h in range(24)], "curtail_on_negative_export": False}),
                "demand_charge": None,
            }
            bp_mr = validate_bess_params({"dp_soc_steps": 21})
            stack_mr = validate_revenue_stacking_config({
                "ancillary_rate_per_kw_year": 120.0,
                "ancillary_reserve_kw": 40.0,
                "ancillary_soc_reserve_pct": 10.0,
                "ancillary_term_years": 3,
                "ppa_cfd": {"mode": "two_way_cfd", "strike_price": 0.50, "covered_share": 1.0, "term_years": 6},
            }, life=10)
            sim_mr = simulate_spot_dp_dispatch(
                series=s_mr, bess_kwh=200.0, pcs_kw=100.0, strategy="spot_dp",
                tariff=tar_mr, bess_params=bp_mr, compute_demand_charge_savings=compute_demand_charge_savings,
                stack_cfg=stack_mr,
            )
            fin_mr = {"project_life_years": 10, "tariff_escalation_pct": 0.0, "first_year_degradation_pct": 0.0, "annual_degradation_pct": 0.0}
            mr_plan = build_bess_candidate_stacking(
                stack_cfg=stack_mr, fin_cfg=fin_mr, tar_cfg=tar_mr, series=s_mr, bp=bp_mr, sim=sim_mr,
                strat="spot_dp", bess_kwh=200.0, pcs_kw=100.0, capex_bess_kwh=200.0, capex_pcs_kw=100.0,
                dc_kw=500.0, allow_grid_override=None, compute_demand_charge_savings=compute_demand_charge_savings,
            )
            mr_sched = mr_plan["schedule"]
            self.assertEqual(len(mr_sched), 10)
            # Years 1-3: ancillary active & CfD active
            self.assertGreater(mr_sched[0]["ancillary_revenue"], 0.0)
            self.assertTrue(mr_sched[0]["ppa_active"])
            self.assertAlmostEqual(mr_sched[0]["regime_dispatch_adj"], 0.0, places=6)
            # Years 4-6: ancillary expired (0.0), CfD still active
            self.assertEqual(mr_sched[3]["ancillary_revenue"], 0.0)
            self.assertTrue(mr_sched[3]["ppa_active"])
            # Years 7-10: both ancillary & CfD expired
            self.assertEqual(mr_sched[6]["ancillary_revenue"], 0.0)
            self.assertFalse(mr_sched[6]["ppa_active"])
            self.assertEqual(mr_sched[6]["ppa_cfd_delta"], 0.0)

            # R3 P1-3: Escalated floor-collar reprices per year (0.45 * 1.20 = 0.54 inside [0.50, 0.70] -> Year 2 delta == 0)
            col_ec = evaluate_economics(
                workspace=ws,
                scenarios=[{"label": "CollarEsc", "annual_yield_kwh": 100000.0, "installed_dc_kw": 100.0}],
                tariff={"mode": "self_consumption_flat", "feed_in_tariff": 0.45, "import_tariff": 0.50, "self_consumption_ratio": 0.8},
                financial={
                    "capex_total": 100000.0, "project_life_years": 3, "discount_rate_pct": 5.0,
                    "first_year_degradation_pct": 0.0, "annual_degradation_pct": 0.0, "tariff_escalation_pct": 20.0,
                    "revenue_stacking": {"ppa_cfd": {"mode": "floor_collar", "floor_price": 0.50, "cap_price": 0.70, "term_years": 3, "covered_share": 1.0, "escalation_pct": 0.0}},
                },
            )
            col_sched = col_ec["scenarios"][0]["revenue_stacking"]["schedule"]
            # R3 P1-4a: 80% self-consumption => only 20,000 kWh export hedged: 20,000 * (0.50 - 0.45) = 1,000.0 (not 5,000.0!)
            self.assertAlmostEqual(col_sched[0]["ppa_cfd_delta"], 1000.0, places=2)
            # Year 2 price = 0.45 * 1.20 = 0.54 inside [0.50, 0.70] => 0.0 top-up!
            self.assertAlmostEqual(col_sched[1]["ppa_cfd_delta"], 0.0, places=2)

            # R3 P1-4b: Legacy non-spot strategies reject ppa_cfd in optimize_bess_sizing
            with self.assertRaisesRegex(ValueError, "ppa_cfd"):
                optimize_bess_sizing(
                    workspace=ws, baseline_csv="cfd_base.csv", installed_dc_kw=500.0,
                    bess_kwh_values=[200.0], pcs_kw_values=[100.0], strategies=["tou_arbitrage"],
                    tariff={"mode": "self_consumption_flat", "feed_in_tariff": 0.30, "import_tariff": 0.60, "self_consumption_ratio": 0.5},
                    financial={"capex_total": 100000.0, "revenue_stacking": {"ppa_cfd": {"mode": "two_way_cfd", "strike_price": 0.45, "term_years": 5}}},
                )

            # R3 P1-5: Leap-year 2024 CSV vs 2025 non-leap baseline rejected on Feb 29 calendar divergence
            leap_csv = ws / "UserHourly" / "leap2024.csv"
            from datetime import datetime, timedelta
            t_leap = datetime(2024, 1, 1, 0, 0)
            leap_lines = ["timestamp,spot_price"] + [f"{(t_leap + timedelta(hours=i)).strftime('%Y-%m-%d %H:%M')},0.30" for i in range(60 * 24)]
            leap_csv.write_text("\n".join(leap_lines) + "\n", encoding="utf-8")
            t_2025_sec = int((datetime(2025, 1, 1, 0, 0) - datetime(1970, 1, 1)).total_seconds())
            with self.assertRaisesRegex(ValueError, "leap-day"):
                load_spot_price_series(
                    validate_spot_price_config({"csv_name": "leap2024.csv"}),
                    n_rows=60 * 24, workspace=ws, expected_start_sec=t_2025_sec, expected_step_sec=3600,
                )

            # R3 P1-2: Non-billing month high load does not disable peak shaving in active billing month
            from pvsyst_auto.workflows._bess_spot import _extract_spot_dispatch_settings
            s_bm = {
                "dt_hours": 1.0, "has_load": True,
                "exp_rates": array("d", [0.2] * 48), "imp_rates": array("d", [0.4] * 48),
                "base_month_peaks": [0.0, 80.0, 1000.0] + [0.0] * 10,
            }
            cfg_bm = _extract_spot_dispatch_settings(
                series=s_bm,
                tariff={"mode": "spot", "spot_price": validate_spot_price_config({"prices": [0.2] * 48}), "demand_charge": {"billing_mode": "demand", "demand_rate_per_kw_month": 40.0, "months": [1]}},
                bess_params=validate_bess_params({}), stack_cfg=None,
            )
            self.assertAlmostEqual(cfg_bm["peak_limit_kw"], 80.0 * 0.85, places=6)

            # R3 P1-1: Expiry regime demand-savings delta is carried separately into Year 2+ without PV degradation
            plan_dem = build_revenue_stacking_schedule(
                stack_cfg=validate_revenue_stacking_config({"ancillary_rate_per_kw_year": 10.0, "ancillary_reserve_kw": 10.0, "ancillary_term_years": 1}, life=2),
                life=2, pcs_kw=50.0, bess_kwh=100.0,
                annual_demand_delta_by_year=[0.0, 0.0, 4000.0],
                tariff_escalation_pct=5.0, deg1_pct=10.0, deg_ann_pct=5.0,
            )
            self.assertAlmostEqual(plan_dem["schedule"][1]["regime_dispatch_adj"], 4000.0 * 1.05, places=2)
            self.assertAlmostEqual(plan_dem["extra_fixed_rev_by_year"][2], 4000.0 * 1.05, places=2)

            # R3 P1-6: Budget check counts extra expiry regimes
            from pvsyst_auto.workflows._bess_spot import _count_extra_expiry_regimes
            self.assertEqual(_count_extra_expiry_regimes(stack_mr, life=10), 2)


if __name__ == "__main__":
    unittest.main()
