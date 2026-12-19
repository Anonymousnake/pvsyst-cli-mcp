"""Monthly demand charges are avoided billed import, not extra energy sales."""
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pvsyst_auto.engineering._economics_monthly import prepare_calendar
from pvsyst_auto.engineering.economics import evaluate_economics
from tests._fixtures import write_sfi_csv


class DemandTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.ws = Path(tmp.name).resolve()
        for directory in ("Results", "UserData"):
            (cls.ws / directory).mkdir()
        cls.hours = [datetime(2023, 1, 1) + timedelta(hours=i) for i in range(8760)]
        cls.pv = [12 if t.hour == 12 else 1 if t.hour == 11 else 0 for t in cls.hours]
        cls.load = [15 if t.hour == 12 else 11 if t.hour == 11 else 6 for t in cls.hours]
        result = cls.ws / "Results/pv.csv"
        write_sfi_csv(result, [("E_Grid", "kWh")], [
            [t.strftime("%d/%m/%y %H:%M"), p] for t, p in zip(cls.hours, cls.pv)])
        (cls.ws / "UserData/load.csv").write_text("timestamp,load_kw\n" + "".join(
            f"{t.isoformat()},{load}\n" for t, load in zip(cls.hours, cls.load)), encoding="utf8")
        cls.sc = dict(label="roof", csv_paths=[result], capex_total=2300, annual_opex=0,
                      installed_dc_kw=10, reference_ghi_kwh_m2=1000)
        cls.fin = dict(project_life_years=2, first_year_degradation_pct=0,
                       annual_degradation_pct=10, discount_rate_pct=0, tariff_escalation_pct=5)
        cls.cal = dict(commissioning_month="2030-01", load_profile_csv="load.csv",
                       revenue_deduction_pct=10, demand_charge=dict(demand_rate_per_kw_month=7,
                       months=list(range(2, 13))), phases=[dict(mode="feed_in", through="2030-02",
                       feed_in_tariff=.2), dict(mode="tou", import_tariff=.8, feed_in_tariff=.2,
                       tou_periods=[dict(name="peak", hours=[12], import_rate=1)])])

    def project(self, scale=1., **kwargs):
        return evaluate_economics(workspace=self.ws, scenarios=[dict(self.sc, csv_weights=[scale])],
                                  financial=self.fin, calendar=self.cal, **kwargs)["scenarios"][0]

    def test_independent_interval_peaks_and_reconciliation(self):
        f = self.project()["financials"]
        monthly = f["monthly_cashflow_schedule"]
        summary = f["calendar_summary"]["demand_charge_summary"]
        baseline = actual = total = 0.
        for year in range(2):
            for month in range(1, 13):
                row = monthly[year * 12 + month - 1]
                fit = year == 0 and month <= 2
                indices = [i for i,t in enumerate(self.hours) if t.month == month]
                peak = max(self.load[i] for i in indices)
                after = max(max(0., self.load[i] - (0 if fit else self.pv[i] * .9**year)) for i in indices)
                rate = 7 * .9 * 1.05**year if month != 1 else 0.
                expected = (peak - after) * rate
                total += expected
                if year == 0:
                    baseline += peak * rate
                    actual += after * rate
                self.assertAlmostEqual(row["demand_savings"], expected, delta=.0051)
                self.assertAlmostEqual(row["energy_benefit"] + expected, row["gross_benefit"])
        self.assertAlmostEqual(summary["year1_baseline_demand_charge"], baseline)
        self.assertAlmostEqual(summary["year1_actual_demand_charge"], actual)
        self.assertAlmostEqual(summary["year1_demand_savings"], baseline - actual)
        self.assertAlmostEqual(summary["lifetime_demand_savings"], total, delta=.0051)
        self.assertAlmostEqual(summary["max_monthly_peak_reduction_kw"], 5.)
        self.assertAlmostEqual(summary["avg_monthly_peak_reduction_kw"], 50/11, delta=.00051)
        self.assertEqual(f["calendar_summary"]["phase_breakdown"][0]["demand_savings"], 0.)
        self.assertAlmostEqual(f["year1_energy_benefit"] + f["year1_demand_savings"], f["year1_gross_benefit"])

    def test_risk_and_root(self):
        out = self.project(sensitivity=dict(variation_pct=10, factors=["yield", "capex", "tariff", "degradation"]),
                           p50_p90=dict(meteo_annual_variab_pct=6))
        risk = out["p50_p90"]
        self.assertAlmostEqual(self.project(risk["factors_vs_sim"]["P90"])["financials"]["npv"],
                               risk["financials"]["P90"]["npv"], delta=.000001)
        low_yield = next(r["low"]["npv"] for r in out["sensitivity"]["factors"] if r["factor"] == "yield")
        self.assertAlmostEqual(low_yield, self.project(.9)["financials"]["npv"], delta=.0001)
        scale = out["financials"]["break_even_yield_kwh"] / sum(self.pv)
        self.assertAlmostEqual(self.project(scale)["financials"]["npv"], 0., delta=.00001)

    def test_guards(self):
        for cal, tar, scenarios in (
            (dict(self.cal, load_profile_csv=None), {}, []),
            (self.cal, {"demand_charge": {}}, []),
            (dict(self.cal, demand_charge={"demand_rate_per_kw_month": -1}), {}, []),
            (self.cal, {}, [{"battery_kwh": 2}]),
        ):
            with self.assertRaises(ValueError):
                prepare_calendar(cal, self.fin, tar, scenarios)
        # These fields have no defined convention in the frozen demand tariff.
        for key, value in [("ratchet_pct", 80), ("day_type", "weekday"), ("peak_hours", [12])]:
            cal = deepcopy(self.cal)
            cal["demand_charge"][key] = value
            with self.assertRaises(ValueError):
                prepare_calendar(cal, self.fin, {}, [])
