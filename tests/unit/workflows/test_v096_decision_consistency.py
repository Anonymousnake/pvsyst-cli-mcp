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
