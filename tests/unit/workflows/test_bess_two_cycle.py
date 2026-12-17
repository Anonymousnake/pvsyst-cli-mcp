"""Unit tests for Phase 2 C&I two-charge-two-discharge TOU+peak BESS dispatch and dual accounting."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.engineering.economics import _validate_tariff
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.workflows.bess_dispatch import (
    _simulate_candidate_fast,
    format_bess_accounting_html,
    resolve_monthly_tou_windows,
    simulate_tou_peak_shaving,
)
from pvsyst_auto.workflows.bess_optimize import _load_baseline_series, optimize_bess_sizing
from tests._fixtures import write_utf8_crlf


def _write_pv_csv(path: Path, *, days: int = 5, start: str = "2024-01-01",
                  noon_reduction_kw: float = 0.0) -> Path:
    t0 = datetime.strptime(start, "%Y-%m-%d")
    lines = [
        "Project;CI_Plant.PRJ", "Simulation variant;VC0",
        "date;E_Grid", ";kW",
    ]
    for d in range(days):
        for h in range(24):
            stamp = (t0 + timedelta(days=d, hours=h)).strftime("%d/%m/%y %H:%M")
            pv = max(0.0, 80.0 * (1.0 - abs(h - 12.5) / 5.0)) if 8 <= h <= 17 else 0.0
            if h in (12, 13):
                pv -= noon_reduction_kw
            lines.append(f"{stamp};{pv:.3f}")
    path.parent.mkdir(parents=True, exist_ok=True)
    write_utf8_crlf(path, "\n".join(lines) + "\n", bom=False)
    return path


def _ci_two_cycle_tou(seasonal: bool = False) -> dict:
    periods = [
        {"name": "night_valley", "hours": [0, 1, 2, 3, 4, 5, 6], "import_rate": 0.25, "export_rate": 0.20},
        {"name": "morning_peak", "hours": [9, 10, 11], "import_rate": 1.15, "export_rate": 0.20},
        {"name": "midday_valley", "hours": [12, 13], "import_rate": 0.30, "export_rate": 0.20},
        {"name": "evening_peak", "hours": [18, 19, 20, 21], "import_rate": 1.35, "export_rate": 0.20},
    ]
    if seasonal:
        periods[1]["months"] = [1, 2, 12]
        periods[3]["day_type"] = "weekday"
    return {
        "mode": "tou",
        "import_tariff": 0.65,
        "feed_in_tariff": 0.20,
        "tou_schedule": periods,
        "demand_charge": {"billing_mode": "demand", "demand_rate_per_kw_month": 40.0},
    }


class BessTwoCycleDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "ws"
        for sub in ("Results", "UserHourly", "LoadProfiles", "Projects", "Models", "ComposPV/PVmodules", "ComposPV/Inverters"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)

    def test_seasonal_two_cycle_and_hourly_load_manifest_plus_dual_accounting(self):
        pv_csv = _write_pv_csv(self.root / "Results" / "ci_pv.csv", days=4, start="2024-01-12")
        # Write 96 hourly external loads (including weekday/weekend variation + 125 kW demand spike at hour 15)
        ld_lines = ["Date,Load_kW"]
        t0 = datetime(2024, 1, 12)
        for i in range(96):
            st = t0 + timedelta(hours=i)
            h = st.hour
            ld = 125.0 if h == 15 else (85.0 if h in (9, 10, 18, 19, 20) else 45.0)
            ld_lines.append(f"{st.strftime('%Y-%m-%d %H:%M')},{ld:.2f}")
        write_utf8_crlf(self.root / "LoadProfiles" / "factory_load.csv", "\n".join(ld_lines) + "\n", bom=False)
        (self.root / "Results" / "factory_load_manifest.json").write_text(
            json.dumps({"normalized_csv": "factory_load.csv"}), encoding="utf-8"
        )

        res = optimize_bess_sizing(
            workspace=self.root,
            baseline_csv=pv_csv.name,
            installed_dc_kw=120.0,
            bess_kwh_values=[200.0],
            pcs_kw_values=[100.0],
            strategies=["tou_peak_shaving"],
            load_profile={"mode": "hourly_csv", "load_manifest_name": "factory_load_manifest.json"},
            tariff=_ci_two_cycle_tou(seasonal=True),
            financial={"fixed_capex": 100000.0, "battery_capex_per_kwh": 900.0, "discount_rate_pct": 6.0},
            bess_params={"cycles_per_day": 2, "allow_grid_charging": True, "demand_reserve_soc": 0.30, "max_daily_cycles": 2.0},
        )
        cand = res["candidates"][0]
        acct = cand["accounting_breakdown"]
        self.assertGreater(acct["extended_grid_charge_delta"]["grid_to_bat_kwh"], 0.0)
        self.assertGreater(acct["extended_grid_charge_delta"]["incremental_year1_benefit"], 0.0)
        self.assertGreater(cand["battery_discharge_kwh"], acct["pvsyst_native_pv_only"]["battery_discharge_kwh"])

        # HTML callout renders both PVsyst native PV-only and grid-charge delta clearly
        callout = format_bess_accounting_html(res, language="zh", currency="CNY")
        self.assertIn("PVsyst 原生纯光充基准口径", callout)
        self.assertIn("扩展谷电电网充电套利增量", callout)

    def test_prepare_load_manifest_schema_watt_scaling_and_seasonal_tou_rep_plan(self):
        (self.root / "UserHourlyParams").mkdir(parents=True, exist_ok=True)
        pv_csv = _write_pv_csv(self.root / "Results" / "watt_pv.csv", days=2, start="2024-07-01")
        t0 = datetime(2024, 7, 1)
        rows = ["Date;P Load", ";W"]
        for i in range(48):
            dt = t0 + timedelta(hours=i)
            rows.append(f"{dt.strftime('%d.%m.%Y %H:%M')};80000")
        target_csv = self.root / "UserHourlyParams" / "prep_load.csv"
        write_utf8_crlf(target_csv, "\n".join(rows) + "\n", bom=False)
        (self.root / "Results" / "prep_load_manifest.json").write_text(
            json.dumps({"artifacts": {"csv": str(target_csv)}}), encoding="utf-8"
        )
        series = _load_baseline_series(pv_csv, tariff=_validate_tariff(_ci_two_cycle_tou()), load_profile={"mode": "hourly_csv", "load_manifest_name": "prep_load_manifest.json"}, workspace=self.root)
        self.assertAlmostEqual(series["load_kw"][0], 80.0, places=6)

        # Summer-only TOU periods should produce an active rep_plan even though Jan has 0 cycles
        summer_tou = {
            "mode": "tou", "import_tariff": 0.60, "feed_in_tariff": 0.20,
            "tou_schedule": [
                {"name": "sum_val", "months": [7], "hours": [0, 1, 2, 3], "import_rate": 0.25, "export_rate": 0.20},
                {"name": "sum_pk", "months": [7], "hours": [18, 19, 20], "import_rate": 1.30, "export_rate": 0.20},
            ],
        }
        _, rep_plan = resolve_monthly_tou_windows(
            tariff=summer_tou, tar_cfg=_validate_tariff(summer_tou),
            bess_params={"cycles_per_day": 2, "round_trip_efficiency": 0.88, "min_spread": 0.05}, max_pcs=50.0,
        )
        self.assertGreater(rep_plan["planned_cycles_count"], 0)

        # HTML formatter avoids "+-" on negative deltas
        neg_html = format_bess_accounting_html(
            {"best": {"year1_gross_benefit": 100.0, "npv": -500.0, "accounting_breakdown": {
                "pvsyst_native_pv_only": {"year1_gross_benefit": 120.0, "npv": 100.0},
                "extended_grid_charge_delta": {"incremental_year1_benefit": -20.0, "incremental_npv": -600.0, "incremental_cycles": 0.5, "grid_to_bat_kwh": 100.0},
            }}},
            language="en", currency="USD",
        )
        self.assertNotIn("+-", neg_html)
        self.assertIn("-600", neg_html)

    def test_anti_demand_spike_reserve_soc_and_max_daily_cycles(self):
        pv_csv = _write_pv_csv(self.root / "Results" / "spike.csv", days=3, start="2024-06-03")
        tariff = _ci_two_cycle_tou(seasonal=False)
        tar_cfg = _validate_tariff(tariff)
        # Constant load 80 kW except spike 120 kW at 15:00
        load_csv = _write_pv_csv(self.root / "LoadProfiles" / "plant_load.csv", days=3, start="2024-06-03")
        t0 = datetime(2024, 6, 3)
        ld_rows = ["Date,P_Load"]
        for i in range(72):
            st = t0 + timedelta(hours=i)
            val = 120.0 if st.hour == 15 else 80.0
            ld_rows.append(f"{st.strftime('%Y-%m-%d %H:%M')},{val:.1f}")
        write_utf8_crlf(load_csv, "\n".join(ld_rows) + "\n", bom=False)

        bp = {
            "soc_min": 0.10, "soc_max": 0.95, "initial_soc": 0.20, "round_trip_efficiency": 0.88,
            "allow_grid_charging": True, "cycles_per_day": 2, "min_spread": 0.05,
            "peak_shaving_limit_kw": 90.0, "demand_reserve_soc": 0.40, "max_daily_cycles": 1.25,
            "grid_charge_peak_margin": 0.98,
        }
        series = _load_baseline_series(pv_csv, tariff=tar_cfg, load_profile={"mode": "hourly_csv", "csv_name": "plant_load.csv"}, workspace=self.root)
        win, _ = resolve_monthly_tou_windows(tariff=tariff, tar_cfg=tar_cfg, bess_params=bp, max_pcs=100.0)
        sim = simulate_tou_peak_shaving(series=series, bess_kwh=200.0, pcs_kw=100.0, tariff=tar_cfg, bess_params=bp, windows=win)

        # Grid valley charging must never exceed baseline monthly peak demand
        self.assertLessEqual(sim["max_monthly_peak_increase_kw"], 0.0)
        self.assertGreater(sim["avg_monthly_peak_reduction_kw"], 0.0)
        # Daily cycles strictly bounded by max_daily_cycles
        self.assertGreater(sim["battery_discharge_kwh"], 0)
        self.assertGreater(sim["max_daily_cycles_observed"], 0)
        self.assertLessEqual(sim["max_daily_cycles_observed"], 1.25 + 1e-6)

    def test_stage2_verify_marks_grid_charge_boundary_and_reconciles_pv_only_baseline(self):
        pv_csv = _write_pv_csv(self.root / "Results" / "stage2_ci.csv", days=365, start="2023-01-01")
        (self.root / "Projects" / "CI.PRJ").write_text("PVObject_=pvProject\n", encoding="utf-8")
        (self.root / "Projects" / "CI.VC0").write_text("PVObject_=pvVariant\n", encoding="utf-8")
        fake_cli = MagicMock(workspace=self.root)

        def _fake_sim(project, variant, *, out_csv, **kwargs):
            # Two hours of 20 kW less export each day, unlike the screening baseline.
            _write_pv_csv(Path(out_csv), days=365, start="2023-01-01", noon_reduction_kw=20)
            return {"warnings": []}

        fake_cli.run_simulation.side_effect = _fake_sim
        store = VariantStore(self.root, ComponentStore(self.root))
        with patch("pvsyst_auto.energy.system.create_grid_storage_system", return_value={"status": "created"}):
            res = optimize_bess_sizing(
                workspace=self.root,
                cli=fake_cli,
                store=store,
                baseline_csv=pv_csv.name,
                installed_dc_kw=120.0,
                bess_kwh_values=[200.0],
                pcs_kw_values=[100.0],
                strategies=["tou_peak_shaving"],
                load_profile={"mode": "constant", "power_kw": 70.0},
                tariff=_ci_two_cycle_tou(seasonal=False),
                financial={"fixed_capex": 100000.0, "battery_capex_per_kwh": 900.0,
                           "project_life_years": 1, "discount_rate_pct": 0,
                           "first_year_degradation_pct": 0, "opex_pct_capex": 0},
                bess_params={"cycles_per_day": 2, "allow_grid_charging": True},
                verify_top_k=1,
                verify_config={"project": "CI.PRJ", "source_variant": "VC0", "battery_file_name": "LFP.BTR", "battery_unit_kwh": 100.0},
                dry_run=False,
                confirm=True,
            )
        comp = res["stage2_verification"]["verified_comparisons"][0]
        self.assertTrue(comp["pvsyst_native_grid_charge_unsupported"])
        self.assertEqual(comp["reconciliation_scope"], "pvsyst_native_pv_only_baseline")
        native = res["best"]["accounting_breakdown"]["pvsyst_native_pv_only"]
        self.assertEqual(native["year1_energy_kwh"], 365 * 400)
        self.assertEqual(comp["fast_model"]["npv"], native["npv"])
        exact_kwh = 365 * (400 - 2 * 20)
        self.assertEqual(comp["pvsyst_exact"]["year1_energy_kwh"], exact_kwh)
        # One year, no discount or OPEX. Only the native CSV exports earn 0.20/kWh.
        exact_npv = exact_kwh * 0.20 - (100000 + 200 * 900)
        self.assertEqual(comp["pvsyst_exact"]["npv"], exact_npv)
        self.assertEqual(comp["deltas"]["npv_diff"], round(exact_npv - native["npv"], 2))
        self.assertLess(comp["deltas"]["npv_diff"], 0)
        extension = comp["extended_grid_charge_delta"]
        self.assertGreater(extension["incremental_npv"], 0)
        self.assertEqual(extension["incremental_npv"], round(res["best"]["npv"] - native["npv"], 2))

    def test_astra_r2_load_alignment_zero_peak_reserve_and_schedule_regressions(self):
        pv_csv = _write_pv_csv(self.root / "Results" / "r2_pv.csv", days=3, start="2024-03-01")
        t0 = datetime(2024, 3, 1)
        # P1 #6: shifted timestamps of matching length must fail alignment
        shifted_lines = ["Date,Load_kW"]
        for i in range(72):
            shifted_lines.append(f"{(t0 + timedelta(hours=i + 1)).strftime('%Y-%m-%d %H:%M')},50.0")
        write_utf8_crlf(self.root / "LoadProfiles" / "shifted.csv", "\n".join(shifted_lines) + "\n", bom=False)
        with self.assertRaisesRegex(ValueError, "timestamp mismatch"):
            _load_baseline_series(pv_csv, tariff=_validate_tariff(_ci_two_cycle_tou()), load_profile={"mode": "hourly_csv", "csv_name": "shifted.csv"}, workspace=self.root)

        # P2 #10: prepared v1 manifest with tampered/non-csv or outside-folder absolute ref fails cleanly
        (self.root / "Results" / "bad_abs_manifest.json").write_text(
            json.dumps({"normalized_csv": str(self.root / "Projects" / "not_load.txt")}), encoding="utf-8"
        )
        with self.assertRaises(ValueError):
            _load_baseline_series(pv_csv, tariff=_validate_tariff(_ci_two_cycle_tou()), load_profile={"mode": "hourly_csv", "load_manifest_name": "bad_abs_manifest.json"}, workspace=self.root)

        # P2 #11: zero-load shutdown month under demand tariff never creates new billed peak
        shut_lines = ["Date,Load_kW"]
        for i in range(72):
            shut_lines.append(f"{(t0 + timedelta(hours=i)).strftime('%Y-%m-%d %H:%M')},0.0")
        write_utf8_crlf(self.root / "LoadProfiles" / "shutdown.csv", "\n".join(shut_lines) + "\n", bom=False)
        tariff_dc = _ci_two_cycle_tou(seasonal=False)
        tar_cfg = _validate_tariff(tariff_dc)
        shut_series = _load_baseline_series(pv_csv, tariff=tar_cfg, load_profile={"mode": "hourly_csv", "csv_name": "shutdown.csv"}, workspace=self.root)
        bp = {"soc_min": 0.1, "soc_max": 0.95, "initial_soc": 0.2, "round_trip_efficiency": 0.88, "allow_grid_charging": True, "cycles_per_day": 2, "min_spread": 0.05}
        win, _ = resolve_monthly_tou_windows(tariff=tariff_dc, tar_cfg=tar_cfg, bess_params=bp, max_pcs=50.0)
        sim_shut = simulate_tou_peak_shaving(series=shut_series, bess_kwh=100.0, pcs_kw=50.0, tariff=tar_cfg, bess_params=bp, windows=win)
        self.assertLessEqual(sim_shut["max_monthly_peak_increase_kw"], 0.0)

        # P2 #13 & P2 #14: out-of-range demand_reserve_soc & monthly_*_hours on legacy tou_arbitrage fail consistently upfront
        with self.assertRaisesRegex(ValueError, "demand_reserve_soc"):
            optimize_bess_sizing(
                workspace=self.root, baseline_csv=pv_csv.name, installed_dc_kw=100.0,
                bess_kwh_values=[100.0], pcs_kw_values=[50.0], strategies=["tou_peak_shaving"],
                load_profile={"mode": "constant", "power_kw": 60.0}, tariff=tariff_dc,
                financial={"fixed_capex": 100000.0, "battery_capex_per_kwh": 900.0},
                bess_params={"soc_min": 0.20, "soc_max": 0.90, "demand_reserve_soc": 0.05},
            )
        with self.assertRaisesRegex(ValueError, "monthly hour overrides"):
            optimize_bess_sizing(
                workspace=self.root, baseline_csv=pv_csv.name, installed_dc_kw=100.0,
                bess_kwh_values=[100.0], pcs_kw_values=[50.0], strategies=["tou_arbitrage"],
                load_profile={"mode": "constant", "power_kw": 60.0}, tariff=tariff_dc,
                financial={"fixed_capex": 100000.0, "battery_capex_per_kwh": 900.0},
                bess_params={"monthly_charge_hours": {"1": [0, 1], "7": [2, 3]}},
            )

        # P2 #12: Stage 2 discloses annual_schedule_equivalence_verified=False when seasonal windows vary across the year
        (self.root / "Projects" / "CI_R2.PRJ").write_text("PVObject_=pvProject\n", encoding="utf-8")
        (self.root / "Projects" / "CI_R2.VC0").write_text("PVObject_=pvVariant\n", encoding="utf-8")
        fake_cli = MagicMock(workspace=self.root)
        fake_cli.run_simulation.side_effect = lambda p, v, *, out_csv, **kw: (_write_pv_csv(Path(out_csv), days=3, start="2024-03-01"), {"warnings": []})[1]
        store = VariantStore(self.root, ComponentStore(self.root))
        with patch("pvsyst_auto.energy.system.create_grid_storage_system", return_value={"status": "created"}):
            res_s2 = optimize_bess_sizing(
                workspace=self.root, cli=fake_cli, store=store, baseline_csv=pv_csv.name,
                installed_dc_kw=100.0, bess_kwh_values=[100.0], pcs_kw_values=[50.0],
                strategies=["tou_peak_shaving"], load_profile={"mode": "constant", "power_kw": 60.0},
                tariff=tariff_dc, financial={"fixed_capex": 100000.0, "battery_capex_per_kwh": 900.0},
                bess_params={"monthly_charge_hours": {"1": [1, 2], "7": [13, 14]}},
                verify_top_k=1, verify_config={"project": "CI_R2.PRJ", "source_variant": "VC0", "battery_file_name": "LFP.BTR", "battery_unit_kwh": 100.0},
                dry_run=False, confirm=True,
            )
        comp_s2 = res_s2["stage2_verification"]["verified_comparisons"][0]
        self.assertFalse(comp_s2["annual_schedule_equivalence_verified"])
        self.assertTrue(any("48-slot" in w for w in comp_s2["warnings"]))

        # Sol R3 P1 #2: both monthly overrides empty -> rebuilt empty 48-slot plan (no stale slots) & non-equivalent
        bp_empty = {"soc_min": 0.1, "soc_max": 0.95, "initial_soc": 0.2, "round_trip_efficiency": 0.88, "allow_grid_charging": True,
                    "cycles_per_day": 2, "min_spread": 0.05, "monthly_charge_hours": {"all": []}, "monthly_discharge_hours": {"all": []}}
        _, empty_plan = resolve_monthly_tou_windows(tariff=tariff_dc, tar_cfg=tar_cfg, bess_params=bp_empty, max_pcs=50.0)
        self.assertEqual(empty_plan["planned_cycles_count"], 0)
        self.assertEqual(sum(empty_plan["charging_schedule_48"]), 0.0)
        self.assertEqual(sum(empty_plan["discharging_schedule_48"]), 0.0)
        with patch("pvsyst_auto.energy.system.create_grid_storage_system", return_value={"status": "created"}):
            res_empty_s2 = optimize_bess_sizing(
                workspace=self.root, cli=fake_cli, store=store, baseline_csv=pv_csv.name,
                installed_dc_kw=100.0, bess_kwh_values=[100.0], pcs_kw_values=[50.0],
                strategies=["tou_peak_shaving"], load_profile={"mode": "constant", "power_kw": 60.0},
                tariff=tariff_dc, financial={"fixed_capex": 100000.0, "battery_capex_per_kwh": 900.0},
                bess_params={"monthly_charge_hours": {"all": []}, "monthly_discharge_hours": {"all": []}},
                verify_top_k=1, verify_config={"project": "CI_R2.PRJ", "source_variant": "VC0", "battery_file_name": "LFP.BTR", "battery_unit_kwh": 100.0, "variant_prefix": "VE"},
                dry_run=False, confirm=True,
            )
        self.assertFalse(res_empty_s2["stage2_verification"]["verified_comparisons"][0]["annual_schedule_equivalence_verified"])

        # Sol R3 P1 #3: daily cycle cap counts battery-side discharge (dis_ac / eta_dis), even at 50% RTE
        cyc_pv = _write_pv_csv(self.root / "Results" / "cyc_50rte.csv", days=1, start="2024-04-01")
        cyc_ld = ["Date,Load_kW"]
        t_c = datetime(2024, 4, 1)
        for i in range(24):
            # Peak at 08-11 & 18-21, zero PV recharge window midday 12-13
            kw = 200.0 if (8 <= i <= 10 or 18 <= i <= 21) else 0.0
            cyc_ld.append(f"{(t_c + timedelta(hours=i)).strftime('%Y-%m-%d %H:%M')},{kw:.1f}")
        write_utf8_crlf(self.root / "LoadProfiles" / "cyc_ld.csv", "\n".join(cyc_ld) + "\n", bom=False)
        cyc_series = _load_baseline_series(cyc_pv, tariff=tar_cfg, load_profile={"mode": "hourly_csv", "csv_name": "cyc_ld.csv"}, workspace=self.root)
        bp_rte50 = {"soc_min": 0.0, "soc_max": 1.0, "initial_soc": 1.0, "round_trip_efficiency": 0.50,
                    "allow_grid_charging": True, "cycles_per_day": 2, "min_spread": 0.05,
                    "peak_shaving_limit_kw": 0.0, "max_daily_cycles": 1.0}
        win_rte50, _ = resolve_monthly_tou_windows(tariff=tariff_dc, tar_cfg=tar_cfg, bess_params=bp_rte50, max_pcs=200.0)
        sim_rte50 = simulate_tou_peak_shaving(series=cyc_series, bess_kwh=100.0, pcs_kw=200.0, tariff=tar_cfg, bess_params=bp_rte50, windows=win_rte50)
        self.assertAlmostEqual(sim_rte50["max_daily_cycles_observed"], 1.0, delta=1e-6)
        self.assertAlmostEqual(sim_rte50["battery_discharge_kwh"], 100.0 * (0.50 ** 0.5), delta=1e-3)

        # Sol R4 P1 #5: constant year-round TOU with tou_peak_shaving still discloses non-equivalence
        with patch("pvsyst_auto.energy.system.create_grid_storage_system", return_value={"status": "created"}):
            res_const_s2 = optimize_bess_sizing(
                workspace=self.root, cli=fake_cli, store=store, baseline_csv=pv_csv.name,
                installed_dc_kw=100.0, bess_kwh_values=[100.0], pcs_kw_values=[50.0],
                strategies=["tou_peak_shaving"], load_profile={"mode": "constant", "power_kw": 60.0},
                tariff=_ci_two_cycle_tou(seasonal=False), financial={"fixed_capex": 100000.0, "battery_capex_per_kwh": 900.0},
                verify_top_k=1, verify_config={"project": "CI_R2.PRJ", "source_variant": "VC0", "battery_file_name": "LFP.BTR", "battery_unit_kwh": 100.0, "variant_prefix": "VC"},
                dry_run=False, confirm=True,
            )
        comp_const = res_const_s2["stage2_verification"]["verified_comparisons"][0]
        self.assertFalse(comp_const["annual_schedule_equivalence_verified"])
        self.assertTrue(any("powershift" in w.lower() or "power_shift" in w.lower() for w in comp_const["warnings"]))

        # Sol R4 P2 #3: empty TOU overrides + constant Stage 1 load without load_manifest_name passes REAL create_grid_storage_system preflight via peak_shaving fallback
        write_utf8_crlf(
            self.root / "Projects" / "CI_R4.PRJ",
            "PVObject_=pvProject\n  Version=8.1.7\n  Comment=CI_R4\nEnd of PVObject pvProject\n",
            bom=False,
        )
        write_utf8_crlf(
            self.root / "Projects" / "CI_R4.VC0",
            (
                "PVObject_=pvVCalcul\n  Comment=CI_R4\n  Version=8.1.7\n  Flags=$00\n"
                "  PVObject_=pvSubArray\n    SubArrayId=1\n    NModSerie=10\n  End of PVObject pvSubArray\n"
                "  PVObject_System=pvSystem\n    Flags=$00\n    SystemType=Grid\n  End of PVObject pvSystem\n"
                "End of PVObject pvVCalcul\n"
            ),
            bom=False,
        )
        (self.root / "ComposPV" / "Batteries").mkdir(parents=True, exist_ok=True)
        write_utf8_crlf(
            self.root / "ComposPV" / "Batteries" / "LFP.BTR",
            "PVObject_=pvBattery\n  Version=8.1.7\n  Flags=$00\n  BattTechnol=Pb_Sealed_AGM\n  CapNomC10=160\n  AlphaSOC=0.2\n  PVObject_Commercial=pvCommercial\n    Manufacturer=Fixture\n    Model=LFP100\n  End of PVObject pvCommercial\nEnd of PVObject pvBattery\n",
            bom=False,
        )
        res_real_empty = optimize_bess_sizing(
            workspace=self.root, cli=fake_cli, store=store, baseline_csv=pv_csv.name,
            installed_dc_kw=100.0, bess_kwh_values=[100.0], pcs_kw_values=[50.0],
            strategies=["tou_peak_shaving"], load_profile={"mode": "constant", "power_kw": 60.0},
            tariff=tariff_dc, financial={"fixed_capex": 100000.0, "battery_capex_per_kwh": 900.0},
            bess_params={"monthly_charge_hours": {"all": []}, "monthly_discharge_hours": {"all": []}},
            verify_top_k=1, verify_config={"project": "CI_R4.PRJ", "source_variant": "VC0", "battery_file_name": "LFP.BTR", "battery_unit_kwh": 100.0, "variant_prefix": "VR"},
            dry_run=False, confirm=True,
        )
        self.assertFalse(res_real_empty["stage2_verification"]["verified_comparisons"][0]["annual_schedule_equivalence_verified"])

        # Sol R4 P2 #5: legacy self_consumption enforces max_daily_cycles=1.0
        sc_pv = self.root / "Results" / "sc_cyc.csv"
        sc_rows = ["Project;CI.PRJ", "Simulation variant;VC0", "date;E_Grid", ";kW"]
        ld_rows = ["Date,Load_kW"]
        for i in range(24):
            dt_i = t_c + timedelta(hours=i)
            pv_kw = 200.0 if (11 <= i <= 13) else 0.0
            ld_kw = 200.0 if (1 <= i <= 3 or 19 <= i <= 21) else 0.0
            sc_rows.append(f"{dt_i.strftime('%d/%m/%y %H:%M')};{pv_kw:.1f}")
            ld_rows.append(f"{dt_i.strftime('%Y-%m-%d %H:%M')},{ld_kw:.1f}")
        write_utf8_crlf(sc_pv, "\n".join(sc_rows) + "\n", bom=False)
        write_utf8_crlf(self.root / "LoadProfiles" / "sc_ld.csv", "\n".join(ld_rows) + "\n", bom=False)
        sc_series = _load_baseline_series(sc_pv, tariff=tar_cfg, load_profile={"mode": "hourly_csv", "csv_name": "sc_ld.csv"}, workspace=self.root)
        bp_sc1 = {"soc_min": 0.0, "soc_max": 1.0, "initial_soc": 1.0, "round_trip_efficiency": 1.0,
                  "allow_grid_charging": False, "cycles_per_day": 2, "min_spread": 0.05, "max_daily_cycles": 1.0}
        sim_sc1 = _simulate_candidate_fast(
            series=sc_series, bess_kwh=100.0, pcs_kw=200.0, strategy="self_consumption",
            tariff=tar_cfg, bess_params=bp_sc1, charge_hours=frozenset(), discharge_hours=frozenset(),
        )
        self.assertAlmostEqual(sim_sc1["battery_discharge_kwh"], 100.0, delta=1e-3)

        # Sol R5 P1 #3: legacy peak_shaving with grid charging and no cycle cap discloses non-equivalence
        with patch("pvsyst_auto.energy.system.create_grid_storage_system", return_value={"status": "created"}):
            res_pk_grid = optimize_bess_sizing(
                workspace=self.root, cli=fake_cli, store=store, baseline_csv=pv_csv.name,
                installed_dc_kw=100.0, bess_kwh_values=[100.0], pcs_kw_values=[50.0],
                strategies=["peak_shaving"], load_profile={"mode": "constant", "power_kw": 60.0},
                tariff=_ci_two_cycle_tou(seasonal=False),
                financial={"fixed_capex": 100000.0, "battery_capex_per_kwh": 900.0},
                bess_params={"allow_grid_charging": True, "peak_shaving_limit_kw": 120.0},
                verify_top_k=1, verify_config={"project": "CI_R2.PRJ", "source_variant": "VC0", "battery_file_name": "LFP.BTR", "battery_unit_kwh": 100.0, "variant_prefix": "VP"},
                dry_run=False, confirm=True,
            )
        comp_pk = res_pk_grid["stage2_verification"]["verified_comparisons"][0]
        self.assertFalse(comp_pk["annual_schedule_equivalence_verified"])
        self.assertTrue(comp_pk["warnings"])

        # Sol R6 P1 #2: legacy peak_shaving with grid charging disabled and peak_shaving_limit_kw=0 discloses non-equivalence
        with patch("pvsyst_auto.energy.system.create_grid_storage_system", return_value={"status": "created"}):
            res_pk_zero = optimize_bess_sizing(
                workspace=self.root, cli=fake_cli, store=store, baseline_csv=pv_csv.name,
                installed_dc_kw=100.0, bess_kwh_values=[100.0], pcs_kw_values=[50.0],
                strategies=["peak_shaving"], load_profile={"mode": "constant", "power_kw": 60.0},
                tariff=_ci_two_cycle_tou(seasonal=False),
                financial={"fixed_capex": 100000.0, "battery_capex_per_kwh": 900.0},
                bess_params={"allow_grid_charging": False, "peak_shaving_limit_kw": 0.0},
                verify_top_k=1, verify_config={"project": "CI_R2.PRJ", "source_variant": "VC0", "battery_file_name": "LFP.BTR", "battery_unit_kwh": 100.0, "variant_prefix": "VZ"},
                dry_run=False, confirm=True,
            )
        comp_pz = res_pk_zero["stage2_verification"]["verified_comparisons"][0]
        self.assertFalse(comp_pz["annual_schedule_equivalence_verified"])
        self.assertTrue(comp_pz["warnings"])


if __name__ == "__main__":
    unittest.main()
