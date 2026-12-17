"""Independent calendar cashflow checks for the v0.75 economics extension."""
from __future__ import annotations

import math
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from pvsyst_auto.engineering.economics import evaluate_economics
from tests._fixtures import write_sfi_csv


BASE = dict(label="PV", annual_yield_kwh=12000, capex_total=100000, installed_dc_kw=10)
FIN = dict(currency="HKD", discount_rate_pct=6, first_year_degradation_pct=0,
           annual_degradation_pct=0, opex_escalation_pct=0)
FIT = dict(label="FiT", mode="feed_in", through="2033-12", feed_in_tariff=3)
SELF = dict(label="Local", mode="self_consumption_flat", self_consumption_ratio=0.75,
            import_tariff=1.4, feed_in_tariff=0)
CAL = dict(commissioning_month="2027-07", phases=[FIT, SELF], allow_annual_uniform_split=True)


def project(scenario=BASE, calendar=CAL, financial=FIN, **kwargs):
    return evaluate_economics(scenarios=[scenario], calendar=calendar,
                              financial=financial, **kwargs)["scenarios"][0]


class MonthlyEconomicsTests(unittest.TestCase):
    def test_inclusive_cutover_and_rollup(self):
        scenario = project()
        self.assertTrue(any("uniform" in w.lower() for w in scenario["warnings"]))
        f = scenario["financials"]
        summary = f["calendar_summary"]
        self.assertEqual(summary["commissioning_month"], "2027-07")
        self.assertEqual(summary["end_month"], "2052-06")
        self.assertEqual(summary["total_months"], 300)
        self.assertEqual(summary["discounting"], "month_end")
        self.assertEqual([r["months"] for r in summary["phase_breakdown"]], [78, 222])
        self.assertEqual(summary["phase_breakdown"][1]["start_month"], "2034-01")
        rows = f["monthly_cashflow_schedule"]
        self.assertEqual(len(rows), 300)
        for idx, date, label, value in ((78, "2033-12", "FiT", 3000), (79, "2034-01", "Local", 1050)):
            row = rows[idx - 1]
            self.assertEqual((row["month_index"], row["calendar_month"], row["phase"]), (idx, date, label))
            self.assertAlmostEqual(row["gross_benefit"], value)
        self.assertEqual(len(f["cashflow_schedule"]), 25)
        self.assertAlmostEqual(f["cashflow_schedule"][6]["gross_benefit"], 6 * (3000 + 1050))
        self.assertAlmostEqual(f["lifetime_gross_benefit"], 78 * 3000 + 222 * 1050)
        self.assertAlmostEqual(f["lifetime_energy_kwh"], 300000)
        self.assertAlmostEqual(f["npv"], rows[-1]["cumulative_discounted_cashflow"])
        compact = project(include_cashflow_schedule=False)["financials"]
        self.assertNotIn("monthly_cashflow_schedule", compact)
        self.assertNotIn("cashflow_schedule", compact)
        self.assertEqual(compact["npv"], f["npv"])

    def test_annuity_and_interpolated_payback(self):
        calendar = dict(CAL, end_month="2033-12", revenue_deduction_pct=3, phases=[FIT])
        cost = 101000
        monthly = 1000 * 3 * .97 - 100
        for discount in (6, 0):
            f = project(dict(BASE, annual_opex=1200), calendar,
                        dict(FIN, discount_rate_pct=discount, upfront_opex=1000))["financials"]
            self.assertEqual(f["calendar_summary"]["total_months"], 78)
            self.assertEqual(len(f["cashflow_schedule"]), 7)
            self.assertAlmostEqual(f["year1_net_benefit"], monthly * 12)
            pv = [monthly / (1 + discount / 100) ** (i / 12) for i in range(1, 79)]
            self.assertAlmostEqual(f["npv"], sum(pv) - cost, places=6)
            self.assertAlmostEqual(f["simple_payback_years"], cost / monthly / 12)
            index = next(i for i in range(78) if sum(pv[:i + 1]) >= cost)
            years = (index + (cost - sum(pv[:index])) / pv[index]) / 12
            self.assertAlmostEqual(f["discounted_payback_years"], years)
            if not discount:
                self.assertEqual(f["simple_payback_years"], f["discounted_payback_years"])
            monthly_rate = (1 + f["irr_pct"] / 100) ** (1 / 12) - 1
            self.assertLess(abs(monthly * (1 - (1 + monthly_rate) ** -78) / monthly_rate - cost), .01)

    def test_roots_and_replacement_timing(self):
        financial = dict(FIN, opex_pct_capex=1.5, opex_per_kw_year=12, opex_escalation_pct=2,
                         salvage_value_pct=6, upfront_opex=600,
                         opex_tiers=[dict(start_year=2, end_year=3, opex_pct_capex=3, escalate=True)],
                         replacement_events=[dict(year=6, cost=501), dict(year=7, cost=8000)])
        cal = dict(CAL, end_month="2033-12", phases=[FIT])
        f = project(dict(BASE, reference_ghi_kwh_m2=1500), cal, financial)["financials"]
        rows = f["monthly_cashflow_schedule"]
        self.assertEqual(len(rows), 78)
        annual = f["cashflow_schedule"]
        self.assertEqual(len(annual), 7)
        # Tier overrides the base for years 2 and 3 only. Escalation runs from commissioning.
        base = 100000 * .015 + 10 * 12
        for year in range(1, 8):
            months = 6 if year == 7 else 12
            monthly_cost = (3000 if year in (2, 3) else base) * 1.02 ** (year - 1) / 12
            adjustment = {6: -501, 7: 6000}.get(year, 0)
            with self.subTest(year=year):
                self.assertAlmostEqual(annual[year - 1]["opex"], months * monthly_cost, delta=.005)
                self.assertAlmostEqual(annual[year - 1]["net_cashflow"],
                                       months * (3000 - monthly_cost) + adjustment, delta=.005)
                for month in range(months):
                    row = rows[(year - 1) * 12 + month]
                    self.assertAlmostEqual(row["opex"], monthly_cost, delta=.005)
                    self.assertAlmostEqual(row["net_cashflow"],
                                           3000 - monthly_cost + (adjustment if month == months - 1 else 0), delta=.005)
        self.assertEqual(sum(y["replacement_cost"] for y in f["cashflow_schedule"]), 501)
        for key, root in (("capex_total", "break_even_capex"), ("annual_yield_kwh", "break_even_yield_kwh")):
            value = f[root]
            self.assertTrue(math.isfinite(value) and value > 0)
            self.assertLess(abs(project({**BASE, key: value}, cal, financial)["financials"]["npv"]), .01)
        self.assertAlmostEqual(f["break_even_pr_pct"], 100 * f["break_even_yield_kwh"] / 15000)
        self.assertIsNone(project()["financials"]["break_even_pr_pct"])
        zero = project(calendar=dict(CAL, phases=[{}]))["financials"]
        self.assertIsNone(zero["break_even_capex"])
        self.assertIsNone(zero["break_even_yield_kwh"])

    def test_calendar_month_mapping_irradiation_and_withholding(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "monthly.csv"
            rows = []
            for i in range(8760):
                t = datetime(2023, 1, 1) + timedelta(hours=i)
                rows.append([t.strftime("%d/%m/%y %H:%M"), {7: 10, 12: 1}.get(t.month, 4), 200])
            spec = dict(label="seasonal", csv_path=path, capex_total=90000, installed_dc_kw=10)
            cal = dict(CAL, allow_annual_uniform_split=False)
            columns = [("E_Grid", "kW"), ("GlobInc", "W/m2")]
            write_sfi_csv(path, columns, rows)
            f = project(spec, cal)["financials"]
            schedule = f["monthly_cashflow_schedule"]
            self.assertEqual(schedule[0]["energy_kwh"], 10 * 31 * 24)
            self.assertEqual(schedule[5]["energy_kwh"], 31 * 24)
            self.assertAlmostEqual(f["break_even_pr_pct"], 100 * f["break_even_yield_kwh"] / (10 * 1752))
            for partial, scope in ((rows[:240], "interval_settlement_only"),
                                   ([rows[0], [rows[1][0], "", 200], *rows[2:]], "incomplete_data_settlement_only")):
                file = Path(folder) / (scope + ".csv")
                write_sfi_csv(file, columns, partial)
                item = project(dict(spec, csv_path=file), cal)
                self.assertEqual(item["evaluation_scope"], scope)
                self.assertIsNone(item["financials"]["npv"])
                self.assertNotIn("monthly_cashflow_schedule", item["financials"])

    def test_explicit_comparisons_and_annual_regression(self):
        scenarios = [dict(BASE, label="B64"), dict(BASE, label="B96", compare_to="B64",
                     annual_yield_kwh=13000, capex_total=110000), dict(BASE, label="B128",
                     compare_to="B96", annual_yield_kwh=14000, capex_total=120000)]
        for calendar in (None, CAL):
            out = evaluate_economics(scenarios=scenarios, calendar=calendar, financial=FIN,
                                     tariff={"feed_in_tariff": 3})["scenarios"]
            self.assertEqual(len(out), 3)
            self.assertEqual([s["label"] for s in out], ["B64", "B96", "B128"])
            self.assertNotIn("comparison", out[0])
            for base, sc in zip(out, out[1:]):
                delta = sc["comparison"]
                self.assertEqual(delta["baseline_label"], base["label"])
                self.assertEqual(delta["delta_capex"], 10000)
                self.assertAlmostEqual(delta["delta_year1_energy_kwh"], 1000)
                self.assertAlmostEqual(delta["delta_lifetime_energy_kwh"], 25000)
                self.assertAlmostEqual(delta["delta_year1_net_benefit"], 3000)
                self.assertAlmostEqual(delta["delta_npv"], sc["financials"]["npv"] - base["financials"]["npv"])
                self.assertAlmostEqual(delta["incremental_npv_per_capex"], delta["delta_npv"] / 10000)
            if calendar is None:
                f = out[0]["financials"]
                self.assertNotIn("calendar_summary", f)
                self.assertNotIn("monthly_cashflow_schedule", f)
                self.assertEqual(f["npv"], round(36000 * (1 - 1.06 ** -25) / .06 - 100000, 2))
        for invalid in ([dict(BASE, compare_to="PV")], [dict(BASE, compare_to="absent")],
                        [BASE, BASE, dict(BASE, label="X", compare_to="PV")]):
            with self.assertRaisesRegex(ValueError, "compare_to"):
                evaluate_economics(scenarios=invalid)

    def test_calendar_guards(self):
        for key in ("vat", "cit", "financing", "bess_augmentation", "revenue_stacking", "p50_p90", "uncertainty"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                project(financial={key: {}})
        for key in ("sensitivity", "monte_carlo", "meter_settlement", "p50_p90", "uncertainty", "batch_summary_csv"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                project(**{key: {}})
        for tar in (dict(mode="tou"), dict(mode="spot"), dict(demand_charge={})):
            with self.assertRaises(ValueError):
                project(tariff=tar)
        for sc in (dict(BASE, battery_kwh=1), dict(BASE, p50_p90={}), dict(BASE, uncertainty={})):
            with self.assertRaises(ValueError):
                project(sc)
        for change in (dict(allow_annual_uniform_split=False), dict(commissioning_month="2027-7"),
                       dict(end_month="2027-06"), dict(end_month="2052-07"), dict(phases=[FIT]),
                       dict(phases=[{}, FIT]), dict(phases=[FIT, FIT]), dict(phases=[]),
                       dict(phases=[dict(mode="self_consumption_flat")]), dict(revenue_deduction_pct=True),
                       dict(discounting="year_end"), dict(allow_annual_uniform_split=1), dict(extra=True)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                project(calendar=dict(CAL, **change))
