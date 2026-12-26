"""Storage rankings must never mix verified months and annual approximations."""
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from pvsyst_auto.workflows._bess_decision import apply_study_ranking, study_bess_gate
from pvsyst_auto.workflows.bess_optimize import optimize_bess_sizing
from pvsyst_auto.workflows.optimize import run_feasibility_study


FLAT = dict(mode="self_consumption_flat", import_tariff=1, feed_in_tariff=0)
FIT = dict(mode="feed_in", feed_in_tariff=0, through="2027-06")


class CalendarWorkspace(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.workspace = Path(temp.name)
        for folder in ("Results", "UserData"):
            (self.workspace / folder).mkdir()

    def profiles(self, readings, shift=0):
        native = ["date;E_Grid", ";kW"]
        load = ["datetime,load_kw"]
        offset = timedelta(hours=shift)
        for index in range(8760):
            stamp = datetime(2023, 1, 1) + timedelta(hours=index)
            generation, demand = readings(stamp)
            native.append(f"{stamp:%d/%m/%y %H:%M};{generation}")
            load.append(f"{(stamp + offset).isoformat()},{demand}")
        (self.workspace / "Results" / "pv.csv").write_text("\n".join(native), encoding="utf-8")
        (self.workspace / "UserData" / "load.csv").write_text("\n".join(load), encoding="utf-8")


class CalendarDecisions(CalendarWorkspace):
    def july_load(self):
        self.profiles(lambda stamp: (10 if stamp.hour == 12 else 0, 5 if stamp.hour == 18 and stamp.month == 7 else 0))

    def size(self, phases, capacities, **calendar):
        return optimize_bess_sizing(workspace=self.workspace, baseline_csv="pv.csv", installed_dc_kw=10,
            bess_kwh_values=capacities, pcs_kw_values=[10], strategies=["self_consumption"],
            financial=dict(fixed_capex=1000, project_life_years=1, first_year_degradation_pct=0,
                           annual_degradation_pct=0, discount_rate_pct=0, tariff_escalation_pct=0),
            calendar=dict(commissioning_month="2027-01", load_profile_csv="load.csv", phases=phases, **calendar),
            tariff=None, verbose=True)

    def assert_dispatch_withheld(self, result):
        self.assertIsNone(result["best"])
        self.assertEqual(result["pareto_frontier"], [])
        self.assertIsNone(result["heatmap"])
        self.assertTrue(all(row["rank"] is None for row in result["candidates"]))
        storage = next(row for row in result["candidates"] if row["bess_kwh"])
        self.assertIsNone(storage["npv"])
        self.assertNotIn("accounting_breakdown", storage)
        decision = result["recommendation"]
        self.assertEqual(decision["scope"], "withheld")
        self.assertEqual(decision["reason"], "partial_year_storage_dispatch")
        self.assertIsNone(decision["selected"])

    def test_storage_only_withholds_while_pv_only_can_rank(self):
        self.july_load()
        result = self.size([FIT, FLAT], [10])
        self.assert_dispatch_withheld(result)
        economics = {"best_scenario": "PV"}
        apply_study_ranking(result, economics, study_bess_gate(result, {}), "PV")
        self.assertIsNone(economics["best_scenario"])
        self.assertIsNone(result["recommendation"]["selected"])
        baseline = self.size([FIT, FLAT], [0])
        self.assertEqual(baseline["best"]["npv"], -1000)
        self.assertEqual(baseline["recommendation"]["selected"]["bess_kwh"], 0)

    def test_storage_dispatch_and_peak_savings_belong_only_to_july(self):
        self.july_load()
        result = self.size([FLAT], [0, 10], demand_charge=dict(months=[7], demand_rate_per_kw_month=2))
        best = result["best"]
        self.assertEqual(best["bess_kwh"], 10)
        self.assertEqual(best["year1_demand_savings"], 10)
        self.assertEqual([row["net_cashflow"] for row in best["monthly_cashflow_schedule"]], [0] * 6 + [165] + [0] * 5)
        self.assertEqual(best["npv"], -835)
        self.assertEqual(result["recommendation"]["selected"]["npv"], -835)
        self.assertEqual(best["accounting_breakdown"]["extended_grid_charge_delta"]["incremental_npv"], 0)

    def test_compare_billing_does_not_promote_the_only_settled_row(self):
        self.july_load()
        result = self.size([FLAT], [0, 10], demand_charge=dict(
            billing_mode="compare", demand_rate_per_kw_month=1, contract_capacity_kva=4,
            capacity_rate_per_kva_month=1))
        self.assertEqual(result["recommendation"]["scope"], "withheld")
        self.assertIsNone(result["recommendation"]["selected"])
        self.assertIsNone(result["best"])
        self.assertEqual(next(row["npv"] for row in result["candidates"] if not row["bess_kwh"]), -1000)

    def test_study_without_native_verification_does_not_choose_the_baseline(self):
        class LocalStore:
            workspace = self.workspace
            components = None

        self.july_load()
        spec = dict(study_name="WithheldStorage", existing_csv="pv.csv", installed_dc_kw=10,
                    financial=dict(fixed_capex=1000, project_life_years=1),
                    calendar=dict(commissioning_month="2027-01", load_profile_csv="load.csv", phases=[FIT, FLAT]),
                    bess_sizing=dict(bess_kwh_values=[0, 10], pcs_kw_values=[10], strategies=["self_consumption"]))
        study = run_feasibility_study(LocalStore(), LocalStore(), spec=spec, dry_run=True, verbose=True)
        self.assertIsNone(study["economics"]["best_scenario"])
        self.assertTrue(all(row["rank"] is None for row in study["economics"]["ranking"]))
        self.assert_dispatch_withheld(study["bess_optimization"])
        summary = study["executive_summary"]
        self.assertEqual(summary["bess_recommendation_scope"], "withheld")
        self.assertFalse(summary["allow_investment_conclusion"])
        for key in ("recommended_bess", "bess_screening_leader", "financial_scenario", "npv"):
            self.assertIsNone(summary.get(key))

    def test_month_end_soc_and_annual_scaling_are_isolated_per_candidate(self):
        self.profiles(lambda stamp: (10 if stamp == datetime(2023, 1, 31, 23) else 0,
                                     10 if stamp == datetime(2023, 2, 1) else 0))
        result = optimize_bess_sizing(workspace=self.workspace, baseline_csv="pv.csv", installed_dc_kw=10,
            bess_kwh_values=[0, 5, 10], pcs_kw_values=[10], strategies=["self_consumption"],
            bess_params=dict(initial_soc=0, soc_min=0, soc_max=1, round_trip_efficiency=1), tariff=None,
            financial=dict(fixed_capex=1000, project_life_years=2, first_year_degradation_pct=0,
                           annual_degradation_pct=10, discount_rate_pct=0, tariff_escalation_pct=0),
            calendar=dict(commissioning_month="2027-01", load_profile_csv="load.csv",
                          phases=[dict(FLAT, through="2027-12"),
                                  dict(FLAT, import_tariff=2, tariff_escalation_pct=10)],
                          demand_charge=dict(months=[2], demand_rate_per_kw_month=2)), verbose=True)
        rows = {row["bess_kwh"]: row for row in result["candidates"]}
        for capacity, first, second in ((0, 0, 0), (5, 5, 5), (10, 10, 9)):
            row = rows[capacity]
            months = row["monthly_cashflow_schedule"]
            self.assertEqual(len(months), 24)
            for index, month in enumerate(months):
                delivered = first if index == 1 else second if index == 13 else 0
                scale = 1 if index < 12 else 1.1
                self.assertAlmostEqual(month["demand_savings"], 2 * delivered * scale)
                self.assertAlmostEqual(month["net_cashflow"], (3 if index < 12 else 4) * delivered * scale)
            self.assertAlmostEqual(row["npv"], -1000 + first * 3 + second * 4.4)
        self.assertEqual(result["recommendation"]["selected"]["bess_kwh"], 10)

    def test_annual_window_strategy_cannot_rank_seasonal_dispatch(self):
        self.july_load()
        phase = dict(mode="tou", import_tariff=1, feed_in_tariff=0,
                     tou_periods=[dict(name="peak", hours=[18], import_rate=2, export_rate=0)])
        result = optimize_bess_sizing(workspace=self.workspace, baseline_csv="pv.csv", installed_dc_kw=10,
            bess_kwh_values=[0, 10], pcs_kw_values=[10], strategies=["tou_arbitrage"],
            bess_params=dict(monthly_charge_hours={"1": [0], "7": [3]}), tariff=None,
            financial=dict(fixed_capex=1000, project_life_years=1),
            calendar=dict(commissioning_month="2027-01", load_profile_csv="load.csv", phases=[phase]))
        self.assertIsNone(result["best"])
        self.assertIsNone(result["recommendation"]["selected"])
        self.assertEqual(result["recommendation"]["reason"], "storage_requires_monthly_dispatch_windows")
        self.assertTrue(all(row["rank"] is None for row in result["candidates"]))
