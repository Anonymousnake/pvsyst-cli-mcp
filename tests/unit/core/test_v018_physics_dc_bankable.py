"""Unit and cross-backend parity tests for v0.18.0: PAN/OND/BTR physics, DC-coupled BESS, augmentation/LCOS, Bankable Excel."""
from __future__ import annotations

from datetime import datetime, timedelta
import math
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import openpyxl

from pvsyst_auto._accel import get_rust_core
from pvsyst_auto.components.single_diode import (
    synthesize_btr_from_datasheet,
    synthesize_ond_from_datasheet,
    synthesize_pan_from_datasheet,
)
from pvsyst_auto.engineering.economics import evaluate_economics
from pvsyst_auto.native import _csv_cache
from pvsyst_auto.workflows.bess_optimize import optimize_bess_sizing
from pvsyst_auto.workflows.report import generate_report


def _write_clipped_sfi_csv(path: Path, *, days: int = 365) -> None:
    lines = [
        "PVsyst Simulated Data;DCClipTest",
        "date;GlobInc;EArray;E_Grid;IL_Pmax;PR;E_User;EFrGrid;EBatCh;EBatDis",
        ";W/m2;kW;kW;kW;ratio;kW;kW;kW;kW",
    ]
    cur = datetime(2024, 1, 1, 0, 0)
    for _ in range(days * 24):
        h = cur.hour
        solar = math.sin(math.pi * (h - 6.0) / 12.0) if 6 <= h <= 18 else 0.0
        dc_raw = 620.0 * solar
        ac_cap = 450.0
        egrid = min(ac_cap, dc_raw * 0.98)
        clip = max(0.0, dc_raw - ac_cap / 0.98)
        load = 220.0 + (140.0 if 8 <= h < 21 else 0.0)
        efr = max(0.0, load - egrid)
        bch = 40.0 if 11 <= h <= 14 else 0.0
        bdis = 35.0 if 18 <= h <= 21 else 0.0
        lines.append(
            f"{cur.strftime('%d/%m/%y %H:%M')};{900.0 * solar:.2f};{dc_raw:.2f};{egrid:.2f};"
            f"{clip:.2f};0.83;{load:.2f};{efr:.2f};{bch:.2f};{bdis:.2f}"
        )
        cur += timedelta(hours=1)
    path.write_bytes(("\r\n".join(lines) + "\r\n").encode("utf-8"))


class V018PhysicsDcBankableTests(unittest.TestCase):
    def test_pan_custom_iam_low_light_and_mu_gamma_calibration(self) -> None:
        iam_pts = [(0.0, 1.0), (30.0, 0.998), (50.0, 0.985), (60.0, 0.962), (70.0, 0.905), (80.0, 0.750), (90.0, 0.0)]
        text, meta = synthesize_pan_from_datasheet(
            manufacturer="CalibLab", model="TOPCon_620W", pnom_w=620.0,
            isc_a=15.95, voc_v=49.8, imp_a=15.05, vmp_v=41.2, width_m=1.134, height_m=2.382,
            n_cells_s=66, n_cells_p=2, mu_pmp_pct_per_c=-0.29, bifaciality_factor=0.80,
            iam_profile_points=iam_pts, low_light_200_rel_eff_pct=-2.2, calibrate_mu_gamma=True,
        )
        self.assertIn("IAMMode=UserProfile", text)
        self.assertIn("NPtsEff=7", text)
        self.assertEqual(meta["iam_mode"], "UserProfile")
        self.assertIn("low_light_calibration", meta)
        self.assertLess(meta["low_light_calibration"]["residual_pct"], 0.25)
        self.assertIn("mu_gamma_calibrated_pmp_pct_per_c", meta)
        self.assertAlmostEqual(meta["mu_gamma_calibrated_pmp_pct_per_c"], -0.29, delta=0.02)

        with self.assertRaises(ValueError):
            synthesize_pan_from_datasheet(
                manufacturer="Bad", model="Bad", pnom_w=500.0, isc_a=13.0, voc_v=48.0, imp_a=12.2, vmp_v=41.0,
                width_m=1.1, height_m=2.1, iam_profile_points=[(10.0, 1.0), (50.0, 0.95)],
            )

    def test_ond_thermal_derating_and_overload_flags_bits_18_19(self) -> None:
        text, meta = synthesize_ond_from_datasheet(
            manufacturer="InvLab", model="SG100CX_Derate", pnom_ac_kw=100.0, pmax_ac_kw=110.0,
            vmpp_min_v=200.0, vmpp_max_v=1000.0, vabs_max_v=1100.0, effic_max_pct=98.7, effic_euro_pct=98.4,
            three_voltage_voltages=(480.0, 620.0, 850.0),
            thermal_derating={
                "tp_nom_c": 45.0, "tp_max_c": 25.0, "tp_lim1_c": 55.0, "p_lim1_kw": 85.0,
                "tp_lim_abs_c": 65.0, "p_lim_abs_kw": 55.0,
            },
        )
        # 3V ($1560) | HasTempLimitation (bit 19 = $80000) | HasPnomOverload (bit 18 = $40000) = $000C1560
        self.assertEqual(meta["flags"], "$000C1560")
        self.assertIn("Flags=$000C1560", text)
        self.assertIn("TPNom=45.0", text)
        self.assertIn("TPMax=25.0", text)
        self.assertIn("TPLim1=55.0", text)
        self.assertIn("TPLimAbs=65.0", text)
        self.assertIn("PLim1=85.000", text)
        self.assertIn("PLimAbs=55.000", text)

        with self.assertRaises(ValueError):
            synthesize_ond_from_datasheet(
                manufacturer="InvLab", model="BadDerate", pnom_ac_kw=100.0,
                vmpp_min_v=200.0, vmpp_max_v=1000.0, vabs_max_v=1100.0,
                thermal_derating={"tp_nom_c": 55.0, "tp_lim1_c": 50.0, "tp_lim_abs_c": 60.0},
            )

    def test_btr_custom_curves_and_limits(self) -> None:
        text, meta = synthesize_btr_from_datasheet(
            manufacturer="CellLab", model="LFP_280Ah_Pack", chemistry="LFP",
            capacity_ah=280.0, n_cells_s=16, soc_min=0.05, soc_max=0.98,
            temp_min_charge_c=2.0, temp_min_disch_c=-15.0, peukert_coeff=1.01, activ_e_res_int=12.5,
            capa_courant_points=[(1.0, 0.96), (2.0, 0.99), (10.0, 1.00)],
            capa_temper_points=[(-10.0, 0.78), (0.0, 0.90), (25.0, 1.00), (45.0, 1.00)],
            nb_cycle_max_points=[(20.0, 15000.0), (80.0, 8000.0), (100.0, 6000.0)],
        )
        self.assertIn("SOCLD=0.05", text)
        self.assertIn("SOCLG=0.98", text)
        self.assertIn("TempMinCharge=2.0", text)
        self.assertIn("TempMinDisch=-15.0", text)
        self.assertIn("PeukertCoeff=1.01", text)
        self.assertIn("ActivE_ResInt=12.500", text)
        self.assertEqual(meta["n_cells_per_block"], 16)

        with self.assertRaises(ValueError):
            synthesize_btr_from_datasheet(
                manufacturer="CellLab", model="Bad", capacity_ah=100.0,
                nb_cycle_max_points=[(20.0, 5000.0), (80.0, 9000.0)],  # must be non-increasing
            )

    def test_analytical_dc_coupled_bess_clipping_recovery_and_rust_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "clipped_8760.csv"
            _write_clipped_sfi_csv(p, days=365)
            tariff = {
                "mode": "tou", "import_tariff": 0.75, "feed_in_tariff": 0.35,
                "tou_schedule": [
                    {"name": "valley", "hours": [0, 1, 2, 3, 4, 5, 6], "import_rate": 0.30, "export_rate": 0.35},
                    {"name": "peak", "hours": [10, 11, 18, 19, 20, 21], "import_rate": 1.25, "export_rate": 0.35},
                ],
                "demand_charge": {"billing_mode": "demand", "demand_rate_per_kw_month": 40.0},
            }
            fin = {
                "capex_per_kw": 3200.0, "battery_capex_per_kwh": 900.0, "opex_pct_capex": 1.5,
                "discount_rate_pct": 6.5, "project_life_years": 20, "annual_degradation_pct": 0.5,
            }
            bp = {
                "coupling": "analytical_dc_coupled", "dc_dc_efficiency": 0.98, "inverter_efficiency": 0.98,
                "inverter_ac_limit_kw": 450.0, "allow_grid_charging": False, "max_daily_cycles": 2.0,
            }
            # Stage 2 native verification must reject analytical_dc_coupled
            with self.assertRaisesRegex(ValueError, "AC-coupled storage only"):
                optimize_bess_sizing(
                    baseline_csv=p, installed_dc_kw=620.0, bess_kwh_values=[400.0], pcs_kw_values=[200.0],
                    tariff=tariff, financial=fin, strategies=["tou_peak_shaving"], bess_params=bp, verify_top_k=1,
                )

            _csv_cache.clear_csv_cache()
            rs_res = optimize_bess_sizing(
                baseline_csv=p, installed_dc_kw=620.0, bess_kwh_values=[0.0, 400.0], pcs_kw_values=[200.0],
                tariff=tariff, financial=fin, strategies=["tou_peak_shaving"], bess_params=bp,
            )
            with patch.dict(os.environ, {"PVSYST_DISABLE_RUST": "1"}):
                py_res = optimize_bess_sizing(
                    baseline_csv=p, installed_dc_kw=620.0, bess_kwh_values=[0.0, 400.0], pcs_kw_values=[200.0],
                    tariff=tariff, financial=fin, strategies=["tou_peak_shaving"], bess_params=bp,
                )

            rs_cand = [c for c in rs_res["candidates"] if c["bess_kwh"] > 0][0]
            py_cand = [c for c in py_res["candidates"] if c["bess_kwh"] > 0][0]
            self.assertEqual(rs_cand["backend"], "analytical_dc_coupled_postprocess")
            self.assertGreater(rs_cand["clipping_recovered_kwh"], 1000.0)
            self.assertGreater(rs_cand["clipping_recovery_pct"], 5.0)
            for k in ("npv", "year1_gross_benefit", "clipping_recovered_kwh", "battery_charge_kwh", "battery_discharge_kwh"):
                self.assertAlmostEqual(rs_cand[k], py_cand[k], delta=1e-2, msg=f"DC-coupled parity mismatch on {k}")

    def test_bess_augmentation_lcos_and_bankable_8_sheet_excel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bankable_8760.csv"
            _write_clipped_sfi_csv(p, days=365)
            fin = {
                "currency": "CNY", "project_life_years": 25, "discount_rate_pct": 6.5,
                "capex_per_kw": 3200.0, "battery_capex_per_kwh": 950.0, "opex_pct_capex": 1.5,
                "vat": {"rate_pct": 13.0, "tariff_includes_vat": True, "deductible_capex_share": 0.85, "surtax_pct": 12.0},
                "cit": {"rate_pct": 25.0, "exempt_years": 3, "half_rate_years": 3, "depreciation_years": 20},
                "financing": {"equity_ratio_pct": 30.0, "loan_tenor_years": 12, "loan_interest_rate_pct": 4.5, "repayment_method": "equal_payment"},
                "bess_augmentation": {
                    "calendar_fade_pct_per_year": 2.0, "cycle_fade_pct_per_1000_efc": 3.5,
                    "min_soh_threshold": 0.80, "target_soh": 1.00, "annual_cost_decline_pct": 4.0,
                },
            }
            tariff = {"mode": "feed_in", "feed_in_tariff": 0.55}
            p50_spec = {"meteo_annual_variab_pct": 4.0, "pv_model_variab_pct": 2.0}
            mc_cfg = {"trials": 300, "seed": 42, "hurdle_irr_pct": 8.0}

            econ = evaluate_economics(
                scenarios=[{"label": "PV_BESS_Bankable", "csv_path": str(p), "installed_dc_kw": 500.0, "battery_kwh": 400.0}],
                tariff=tariff, financial=fin, p50_p90=p50_spec, monte_carlo=mc_cfg,
            )
            sc = econ["scenarios"][0]
            aug = sc["bess_augmentation"]
            self.assertTrue(aug["enabled"])
            self.assertGreaterEqual(aug["tranche_count"], 2)
            self.assertGreater(aug["total_augmented_kwh"], 100.0)
            self.assertGreater(aug["lcos"], 0.0)
            self.assertIn("P90", sc["p50_p90"]["financials"])
            self.assertIsNotNone(sc["p50_p90"]["financials"]["P90"]["min_dscr"])

            ws = Path(tmp) / "ws"
            (ws / "Results").mkdir(parents=True)
            (ws / "Results" / "bankable_8760.csv").write_bytes(p.read_bytes())
            rep = generate_report(
                workspace=ws,
                title="Bankable PV+BESS Study", output_name="bankable_report.html", excel_output_name="bankable_report.xlsx",
                scenarios=[{"label": "PV_BESS_Bankable", "csv_name": "bankable_8760.csv", "installed_dc_kw": 500.0, "battery_kwh": 400.0}],
                financial=fin, tariff=tariff, p50_p90=p50_spec, monte_carlo=mc_cfg, language="en", overwrite=True,
            )
            self.assertEqual(len(rep["excel_sheets"]), 8)
            self.assertIn("Bankable_DSCR", rep["excel_sheets"])
            self.assertIn("BESS_Augmentation_LCOS", rep["excel_sheets"])
            self.assertIn("Monte_Carlo_Risk", rep["excel_sheets"])

            wb = openpyxl.load_workbook(Path(rep["excel_report_path"]), data_only=False)
            ws_dscr = wb["Bankable_DSCR"]
            self.assertEqual(ws_dscr["A4"].value, "P50")
            self.assertIn('IF(F4=""', str(ws_dscr["I4"].value))
            ws_aug = wb["BESS_Augmentation_LCOS"]
            self.assertTrue(str(ws_aug["E2"].value).startswith("=IF("))
            ws_mc = wb["Monte_Carlo_Risk"]
            self.assertTrue(str(ws_mc["L4"].value).startswith("=IF("))
            wb.close()

    def test_codex_r1_dc_coupled_invariants_rust_and_python(self) -> None:
        from array import array
        from pvsyst_auto.workflows._bess_dc import simulate_dc_coupled_dispatch
        from pvsyst_auto.workflows.bess_dispatch import compute_demand_charge_savings, validate_bess_params

        windows = {(m, dt): (frozenset([0, 1]), frozenset([18, 19])) for m in range(1, 13) for dt in ("weekday", "weekend")}
        tariff_tou = {
            "mode": "tou", "import_tariff": 0.5, "feed_in_tariff": 0.2,
            "self_consumption_ratio": 0.0, "demand_charge": None,
        }

        def _make_series(pv, clip, load, hours, imp=None, exp=None):
            n = len(pv)
            return {
                "dt_hours": 1.0,
                "months": array("B", [1] * n),
                "hours": array("B", hours),
                "day_keys": array("I", [1] * n),
                "weekends": array("B", [0] * n),
                "pv_kw": array("d", pv),
                "clipped_kw": array("d", clip),
                "load_kw": array("d", load),
                "imp_rates": array("d", imp or [0.3 if h < 6 else 1.2 for h in hours]),
                "exp_rates": array("d", exp or [0.2] * n),
                "has_load": True,
                "has_clipping_col": True,
                "peak_pv_ac_kw": max(pv) if pv else 0.0,
                "base_month_peaks": [0.0, max(load) if load else 0.0] + [0.0] * 11,
                "max_load": max(load) if load else 0.0,
            }

        for disable_rust in ("0", "1"):
            env = {"PVSYST_DISABLE_RUST": "1"} if disable_rust == "1" else {}
            with patch.dict(os.environ, env):
                # P0-1: Forward and reverse hybrid inverter AC limit (50 kW)
                s_lim = _make_series([100.0, 0.0], [0.0, 0.0], [30.0, 0.0], [12, 0])
                bp_lim = validate_bess_params({
                    "coupling": "analytical_dc_coupled", "inverter_ac_limit_kw": 50.0,
                    "allow_grid_charging": True, "soc_min": 0.0, "soc_max": 1.0, "initial_soc": 0.0,
                    "round_trip_efficiency": 1.0, "dc_dc_efficiency": 1.0, "inverter_efficiency": 1.0,
                })
                r_lim = simulate_dc_coupled_dispatch(
                    series=s_lim, bess_kwh=500.0, pcs_kw=200.0, strategy="tou_arbitrage",
                    tariff=tariff_tou, bess_params=bp_lim, windows=windows,
                    compute_demand_charge_savings=compute_demand_charge_savings,
                )
                # Forward: PV capped at 50 kW AC (30 kW load + 20 kW export max); reverse grid charge <= 50 kW
                self.assertLessEqual(r_lim["pv_export_kwh"], 20.0 + 1e-6)
                self.assertLessEqual(r_lim["grid_to_bat_kwh"], 50.0 + 1e-6)

                # P1-1: Pure peak_shaving must NOT discharge when net_load <= peak_limit
                s_pk = _make_series([0.0, 0.0], [0.0, 0.0], [40.0, 120.0], [10, 11])
                bp_pk = validate_bess_params({
                    "coupling": "analytical_dc_coupled", "inverter_ac_limit_kw": 200.0,
                    "peak_shaving_limit_kw": 80.0, "allow_grid_charging": False,
                    "soc_min": 0.0, "soc_max": 1.0, "initial_soc": 1.0,
                    "round_trip_efficiency": 1.0, "dc_dc_efficiency": 1.0, "inverter_efficiency": 1.0,
                })
                r_pk = simulate_dc_coupled_dispatch(
                    series=s_pk, bess_kwh=40.0, pcs_kw=100.0, strategy="peak_shaving",
                    tariff=tariff_tou, bess_params=bp_pk, windows=windows,
                    compute_demand_charge_savings=compute_demand_charge_savings,
                )
                # Entire 40 kWh reserved for hour 2 (120 -> 80 kW peak)
                self.assertAlmostEqual(r_pk["battery_discharge_kwh"], 40.0, delta=1e-3)
                self.assertAlmostEqual(r_pk["grid_import_kwh"], 120.0, delta=1e-3)

                # P1-2: No simultaneous clipping charge + discharge in one interval
                s_sim = _make_series([50.0], [40.0], [100.0], [12])
                bp_sim = validate_bess_params({
                    "coupling": "analytical_dc_coupled", "inverter_ac_limit_kw": 60.0,
                    "allow_grid_charging": False, "soc_min": 0.0, "soc_max": 1.0, "initial_soc": 0.0,
                    "round_trip_efficiency": 1.0, "dc_dc_efficiency": 1.0, "inverter_efficiency": 1.0,
                })
                r_sim = simulate_dc_coupled_dispatch(
                    series=s_sim, bess_kwh=100.0, pcs_kw=100.0, strategy="self_consumption",
                    tariff=tariff_tou, bess_params=bp_sim, windows=windows,
                    compute_demand_charge_savings=compute_demand_charge_savings,
                )
                # 10 kW of clip_dc routes through inverter headroom (50 -> 60 kW), remaining 30 kW charges battery, 0 discharge
                self.assertAlmostEqual(r_sim["clipping_recovered_kwh"], 30.0, delta=1e-3)
                self.assertAlmostEqual(r_sim["battery_discharge_kwh"], 0.0, delta=1e-6)

                # P1-3: Zero-PV grid arbitrage must NOT inflate PV yield or self-consumption
                s_arb = _make_series([0.0, 0.0], [0.0, 0.0], [0.0, 50.0], [1, 18], imp=[0.2, 1.2], exp=[0.2, 0.2])
                bp_arb = validate_bess_params({
                    "coupling": "analytical_dc_coupled", "inverter_ac_limit_kw": 100.0,
                    "allow_grid_charging": True, "soc_min": 0.0, "soc_max": 1.0, "initial_soc": 0.0,
                    "round_trip_efficiency": 1.0, "dc_dc_efficiency": 1.0, "inverter_efficiency": 1.0,
                })
                r_arb = simulate_dc_coupled_dispatch(
                    series=s_arb, bess_kwh=100.0, pcs_kw=50.0, strategy="tou_arbitrage",
                    tariff=tariff_tou, bess_params=bp_arb, windows=windows,
                    compute_demand_charge_savings=compute_demand_charge_savings,
                )
                self.assertEqual(r_arb["self_consumed_kwh"], 0.0)
                self.assertEqual(r_arb["year1_energy_kwh"], 0.0)
                self.assertGreater(r_arb["year1_gross_benefit"], 40.0)

        # P2-2: Rust PyO3 boundary rejects NaN in exp_rates
        rs = get_rust_core()
        if rs is not None and hasattr(rs, "dispatch_dc_coupled_rs"):
            with self.assertRaises(ValueError):
                rs.dispatch_dc_coupled_rs(
                    1.0, array("I", [1]), array("B", [0]), array("B", [1]), array("B", [12]),
                    array("d", [10.0]), array("d", [0.0]), array("d", [5.0]), array("d", [0.5]),
                    array("d", [float("nan")]), True, 50.0, 25.0, 0.1, 0.9, 0.5, 0.1,
                    0.9, 0.98, 0.98, 100.0, False, None, None, 0.98, False, 0.0,
                    bytes(624), [0.0] * 13, 5.0, 0,
                )

    def test_codex_r1_augmentation_lcos_excel_gate_and_physics(self) -> None:
        from pvsyst_auto.components.builder import build_sourced_component
        from pvsyst_auto.components.store import ComponentStore
        from pvsyst_auto.workflows._excel_bankable import append_bankable_sheets

        # P0-2 + P0-3 + P1-5: Unified full replacement + charging cost in Excel LCOS + zero measured discharge
        with tempfile.TemporaryDirectory() as tmp:
            p_zero = Path(tmp) / "zero_bess_8760.csv"
            lines = [
                "PVsyst Simulated Data;ZeroBess",
                "date;GlobInc;E_Grid;E_User;EFrGrid;EBatCh;EBatDis;IL_Pmax",
                ";W/m2;kW;kW;kW;kW;kW;ratio",
            ]
            cur = datetime(2024, 1, 1, 0, 0)
            for _ in range(365 * 24):
                lines.append(f"{cur.strftime('%d/%m/%y %H:%M')};200;50;30;10;0;0;0.01")
                cur += timedelta(hours=1)
            p_zero.write_bytes(("\r\n".join(lines) + "\r\n").encode("utf-8"))

            # P1-7: AC-only BESS sizing ignores IL_Pmax with ratio unit
            ac_res = optimize_bess_sizing(
                baseline_csv=p_zero, installed_dc_kw=100.0, bess_kwh_values=[50.0], pcs_kw_values=[25.0],
                tariff={"mode": "self_consumption_flat", "import_tariff": 0.8, "feed_in_tariff": 0.3},
                financial={"capex_per_kw": 3000.0, "battery_capex_per_kwh": 900.0, "opex_pct_capex": 1.0, "discount_rate_pct": 6.0, "project_life_years": 10},
                strategies=["self_consumption"],
            )
            self.assertEqual(len(ac_res["candidates"]), 1)

            # P1-5: Measured EBatDis=0 -> annual_efc=0.0, lcos=None (NOT fabricated 300 EFC)
            econ_zero = evaluate_economics(
                scenarios=[{"label": "ZeroDis", "csv_path": str(p_zero), "installed_dc_kw": 100.0, "battery_kwh": 100.0}],
                tariff={"mode": "self_consumption_flat", "import_tariff": 0.8, "feed_in_tariff": 0.3},
                financial={
                    "capex_per_kw": 3000.0, "battery_capex_per_kwh": 900.0, "opex_pct_capex": 1.0,
                    "discount_rate_pct": 6.0, "project_life_years": 10,
                    "bess_augmentation": {"calendar_fade_pct_per_year": 2.0, "min_soh_threshold": 0.80, "target_soh": 1.0},
                },
            )
            self.assertEqual(econ_zero["scenarios"][0]["bess_augmentation"]["annual_efc"], 0.0)
            self.assertIsNone(econ_zero["scenarios"][0]["bess_augmentation"]["lcos"])

            # P0-2: Full battery replacement in Year 3 suppresses overlapping augmentation top-up & unifies LCOS
            econ_unif = evaluate_economics(
                scenarios=[{"label": "Unif", "annual_yield_kwh": 100000.0, "installed_dc_kw": 100.0, "battery_kwh": 100.0}],
                tariff={"mode": "feed_in", "feed_in_tariff": 0.5},
                financial={
                    "capex_per_kw": 3000.0, "battery_capex_per_kwh": 900.0, "opex_pct_capex": 1.0,
                    "discount_rate_pct": 6.0, "project_life_years": 5,
                    "battery_replacement_year": 3, "battery_replacement_cost": 10000.0,
                    "bess_augmentation": {
                        "calendar_fade_pct_per_year": 10.0, "cycle_fade_pct_per_1000_efc": 0.0,
                        "min_soh_threshold": 0.80, "target_soh": 1.0, "annual_efc": 200.0,
                        "charging_cost_per_kwh": 0.50,
                    },
                },
                include_cashflow_schedule=True,
            )
            sc_u = econ_unif["scenarios"][0]
            aug_u = sc_u["bess_augmentation"]
            y3 = aug_u["schedule"][2]
            self.assertEqual(y3["replacement_cost"], 10000.0)
            self.assertEqual(y3["augmentation_cost"], 0.0)
            self.assertEqual(y3["soh_end"], 1.0)
            self.assertEqual(sc_u["financials"]["cashflow_schedule"][2]["replacement_cost"], 10000.0)

            # P0-3 + P1-6: Excel Sheet 7 includes charging cost formula & respects gate_blocked=True
            wb_ok = openpyxl.Workbook()
            append_bankable_sheets(wb_ok, prim_econ=sc_u, prim_fin=sc_u["financials"], language="en", gate_blocked=False)
            ws7 = wb_ok["BESS_Augmentation_LCOS"]
            self.assertEqual(ws7["G2"].value, 0.5)
            self.assertIn("$G$2", str(ws7["J5"].value))
            self.assertIn('"N/A"', str(ws7["E2"].value))
            wb_ok.close()

            wb_blk = openpyxl.Workbook()
            append_bankable_sheets(wb_blk, prim_econ=sc_u, prim_fin=sc_u["financials"], language="en", gate_blocked=True)
            ws7b = wb_blk["BESS_Augmentation_LCOS"]
            self.assertIn("[DIAGNOSTIC ONLY]", str(ws7b["A1"].value))
            self.assertEqual(ws7b["E2"].value, "BLOCKED")
            self.assertEqual(ws7b["B2"].value, "BLOCKED")
            wb_blk.close()

            # P1-8 + P2-1: Unreachable low-light target & post-rounding precision collisions rejected
            with self.assertRaisesRegex(ValueError, "unreachable"):
                synthesize_pan_from_datasheet(
                    manufacturer="CalibLab", model="TOPCon_620W", pnom_w=620.0,
                    isc_a=15.95, voc_v=49.8, imp_a=15.05, vmp_v=41.2, width_m=1.134, height_m=2.382,
                    n_cells_s=66, n_cells_p=2, low_light_200_rel_eff_pct=-12.0,
                )
            with self.assertRaisesRegex(ValueError, "0.1 deg resolution"):
                synthesize_pan_from_datasheet(
                    manufacturer="CalibLab", model="DupIAM", pnom_w=500.0,
                    isc_a=13.0, voc_v=48.0, imp_a=12.2, vmp_v=41.0, width_m=1.1, height_m=2.1,
                    iam_profile_points=[(0.0, 1.0), (20.01, 0.99), (20.04, 0.98), (90.0, 0.0)],
                )
            with self.assertRaisesRegex(ValueError, "distinct 0.01 SOC"):
                synthesize_btr_from_datasheet(
                    manufacturer="CellLab", model="DupSOC", capacity_ah=100.0, soc_min=0.401, soc_max=0.404,
                )

            # P1-9: build_sourced_component forwards advanced_physics cleanly
            ws_dir = Path(tmp) / "PVsyst8.1_Data"
            (ws_dir / "ComposPV" / "Inverters").mkdir(parents=True)
            (ws_dir / "Results").mkdir(parents=True)
            cs = ComponentStore(ws_dir)
            built = build_sourced_component(
                cs, component_type="OND", new_name="AdvInv.OND", manufacturer="InvLab", model="SG100_Adv",
                sources={"ds": {"title": "InvLab SG100_Adv Datasheet", "kind": "manufacturer", "locator": "InvLab SG100_Adv datasheet p.1", "text": "InvLab SG100_Adv PNomConv 100 kW PMaxOUT 110 kW VMppMin 200 V VMPPMax 1000 V VAbsMax 1100 V"}},
                declarations=[
                    {"field": "PNomConv", "value": 100.0, "unit": "kW", "source_id": "ds", "excerpt": "PNomConv 100 kW", "source_value_text": "100", "source_unit_text": "kW"},
                    {"field": "PMaxOUT", "value": 110.0, "unit": "kW", "source_id": "ds", "excerpt": "PMaxOUT 110 kW", "source_value_text": "110", "source_unit_text": "kW"},
                    {"field": "VMppMin", "value": 200.0, "unit": "V", "source_id": "ds", "excerpt": "VMppMin 200 V", "source_value_text": "200", "source_unit_text": "V"},
                    {"field": "VMPPMax", "value": 1000.0, "unit": "V", "source_id": "ds", "excerpt": "VMPPMax 1000 V", "source_value_text": "1000", "source_unit_text": "V"},
                    {"field": "VAbsMax", "value": 1100.0, "unit": "V", "source_id": "ds", "excerpt": "VAbsMax 1100 V", "source_value_text": "1100", "source_unit_text": "V"},
                ],
                dry_run=False, acknowledge_inherited_model=True,
                advanced_physics={"thermal_derating": {"tp_nom_c": 45.0, "tp_max_c": 25.0, "tp_lim1_c": 55.0, "p_lim1_kw": 85.0, "tp_lim_abs_c": 65.0, "p_lim_abs_kw": 55.0}},
            )
            self.assertTrue(built["component_created"])
            self.assertEqual(built["synthesized_metadata"]["flags"], "$000C0570")

    def test_codex_r2_residual_closures(self) -> None:
        from array import array
        from pvsyst_auto.workflows._bess_dc import simulate_dc_coupled_dispatch
        from pvsyst_auto.workflows.bess_dispatch import compute_demand_charge_savings, validate_bess_params

        windows = {(m, dt): (frozenset([12]), frozenset([18])) for m in range(1, 13) for dt in ("weekday", "weekend")}
        tariff_tou = {
            "mode": "tou", "import_tariff": 0.40, "feed_in_tariff": 0.08,
            "self_consumption_ratio": 1.0, "demand_charge": None,
        }

        for disable_rust in ("0", "1"):
            env = {"PVSYST_DISABLE_RUST": "1"} if disable_rust == "1" else {}
            with patch.dict(os.environ, env):
                # R2 P1-2: No simultaneous opposite-direction inverter flow (40 kW PV forward -> 0 kW reverse grid charge)
                s_mix = {
                    "dt_hours": 1.0, "months": array("B", [1]), "hours": array("B", [12]),
                    "day_keys": array("I", [1]), "weekends": array("B", [0]),
                    "pv_kw": array("d", [40.0]), "clipped_kw": array("d", [0.0]), "load_kw": array("d", [60.0]),
                    "imp_rates": array("d", [0.10]), "exp_rates": array("d", [0.08]),
                    "has_load": True, "has_clipping_col": True, "peak_pv_ac_kw": 40.0,
                    "base_month_peaks": [0.0, 60.0] + [0.0] * 11, "max_load": 60.0,
                }
                bp_mix = validate_bess_params({
                    "coupling": "analytical_dc_coupled", "inverter_ac_limit_kw": 50.0,
                    "allow_grid_charging": True, "soc_min": 0.0, "soc_max": 1.0, "initial_soc": 0.0,
                    "round_trip_efficiency": 1.0, "dc_dc_efficiency": 1.0, "inverter_efficiency": 1.0,
                })
                r_mix = simulate_dc_coupled_dispatch(
                    series=s_mix, bess_kwh=100.0, pcs_kw=50.0, strategy="tou_arbitrage",
                    tariff=tariff_tou, bess_params=bp_mix, windows=windows,
                    compute_demand_charge_savings=compute_demand_charge_savings,
                )
                self.assertEqual(r_mix["grid_to_bat_kwh"], 0.0)

                # R2 P1-3: No-load grid-charged arbitrage exported at 0.08 after charging at 0.10 -> net loss (-1.0)
                s_nl = {
                    "dt_hours": 1.0, "months": array("B", [1, 1]), "hours": array("B", [12, 18]),
                    "day_keys": array("I", [1, 1]), "weekends": array("B", [0, 0]),
                    "pv_kw": array("d", [0.0, 0.0]), "clipped_kw": array("d", [0.0, 0.0]), "load_kw": array("d", [0.0, 0.0]),
                    "imp_rates": array("d", [0.10, 0.40]), "exp_rates": array("d", [0.08, 0.08]),
                    "has_load": False, "has_clipping_col": True, "peak_pv_ac_kw": 0.0,
                    "base_month_peaks": [0.0] * 13, "max_load": 0.0,
                }
                r_nl = simulate_dc_coupled_dispatch(
                    series=s_nl, bess_kwh=50.0, pcs_kw=50.0, strategy="tou_arbitrage",
                    tariff=tariff_tou, bess_params=bp_mix, windows=windows,
                    compute_demand_charge_savings=compute_demand_charge_savings,
                )
                self.assertAlmostEqual(r_nl["year1_gross_benefit"], -1.0, delta=1e-4)

        # R2 P0-1 + P1-4 + P1-5: Typed replaces_battery flag + charge-only CSV + pre-aug SOH warning
        with tempfile.TemporaryDirectory() as tmp:
            p_ch_only = Path(tmp) / "ch_only_8760.csv"
            lines = ["PVsyst Simulated Data;ChOnly", "date;GlobInc;E_Grid;EBatCh", ";W/m2;kW;kW"]
            cur = datetime(2024, 1, 1, 0, 0)
            for _ in range(365 * 24):
                lines.append(f"{cur.strftime('%d/%m/%y %H:%M')};200;50;5")
                cur += timedelta(hours=1)
            p_ch_only.write_bytes(("\r\n".join(lines) + "\r\n").encode("utf-8"))

            econ = evaluate_economics(
                scenarios=[{"label": "TypedRepl", "csv_path": str(p_ch_only), "installed_dc_kw": 100.0, "battery_kwh": 100.0}],
                tariff={"mode": "feed_in", "feed_in_tariff": 0.5},
                financial={
                    "capex_per_kw": 3000.0, "battery_capex_per_kwh": 900.0, "opex_pct_capex": 1.0,
                    "discount_rate_pct": 6.0, "project_life_years": 5,
                    "replacement_events": [
                        {"year": 2, "cost": 5000.0, "label": "BESS fire suppression replacement", "replaces_battery": False},
                        {"year": 3, "cost": 10000.0, "label": "Pack exchange", "replaces_battery": True},
                        {"year": 4, "cost": 0.0, "label": "LTSA warranty swap", "replaces_battery": True},
                    ],
                    "bess_augmentation": {
                        "calendar_fade_pct_per_year": 12.0, "cycle_fade_pct_per_1000_efc": 0.0,
                        "min_soh_threshold": 0.90, "target_soh": 1.0, "augmentation_years": [1, 2, 3, 4],
                    },
                },
            )
            sc = econ["scenarios"][0]
            aug = sc["bess_augmentation"]
            # Charge-only CSV has no EBatDis -> falls back to 300 EFC (not false measured 0.0)
            self.assertEqual(aug["annual_efc"], 300.0)
            # Year 2 fire suppression (replaces_battery=False) did NOT book as battery full replacement
            self.assertEqual(aug["schedule"][1]["replacement_cost"], 0.0)
            # Year 3 "Pack exchange" (replaces_battery=True) DID unify as full replacement (no top-up double charge)
            self.assertEqual(aug["schedule"][2]["replacement_cost"], 10000.0)
            self.assertEqual(aug["schedule"][2]["augmentation_cost"], 0.0)
            # Year 4 $0 LTSA warranty swap (replaces_battery=True, cost=0) also resets SOH & suppresses top-up
            self.assertEqual(aug["schedule"][3]["replacement_cost"], 0.0)
            self.assertEqual(aug["schedule"][3]["augmentation_cost"], 0.0)
            self.assertEqual(aug["schedule"][3]["soh_end"], 1.0)
            # Pre-augmentation SOH < 0.90 emits unanchored revenue warning even with yearly top-ups
            self.assertTrue(any("bess_augmentation" in w for w in sc["warnings"]))

        # R2 P1-6 + P2-7: No-candidate low-light raises ValueError; bool rejected for numeric advanced_physics
        with self.assertRaisesRegex(ValueError, "no valid single-diode solution"):
            synthesize_pan_from_datasheet(
                manufacturer="Bad", model="NoSol", pnom_w=680.0,
                isc_a=15.95, voc_v=49.8, imp_a=15.7, vmp_v=43.8, width_m=1.13, height_m=2.38,
                n_cells_s=66, n_cells_p=2, low_light_200_rel_eff_pct=-2.2,
            )
        with self.assertRaisesRegex(ValueError, "not bool"):
            synthesize_btr_from_datasheet(
                manufacturer="CellLab", model="BoolTemp", capacity_ah=100.0, temp_min_charge_c=True,
            )


if __name__ == "__main__":
    unittest.main()
