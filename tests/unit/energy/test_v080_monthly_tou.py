"""Calendar TOU settles native PVsyst intervals, then prices each project month."""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from pvsyst_auto.engineering._economics_monthly import prepare_calendar
from pvsyst_auto.engineering._economics_monthly_tou import (
    settle_monthly_tou_profile, validate_phase_tou_periods,
)
from pvsyst_auto.engineering.economics import (
    _settle_multi_csv_year1, _validate_tariff, evaluate_economics,
)
from tests._fixtures import write_sfi_csv


RULES = [
    dict(name="working", hours=[8, 9], day_type="weekday", import_rate=2, export_rate=1),
    dict(name="rest", hours=[8, 9], day_type="weekend", import_rate=1.5, export_rate=.75),
    dict(name="summer", hours=[12], months=[6, 7, 8], import_rate=3, export_rate=2),
]
PHASE = dict(mode="tou", import_tariff=1, feed_in_tariff=.25, self_consumption_ratio=.5,
             tou_periods=RULES)
CAL = dict(commissioning_month="2031-07", phases=[PHASE])
FIN = dict(project_life_years=1, first_year_degradation_pct=0, annual_degradation_pct=0,
           tariff_escalation_pct=0)
BASE = dict(label="PV", capex_total=100000, installed_dc_kw=10, reference_ghi_kwh_m2=1600)


def projection(sc, cal=CAL, financial=FIN):
    return evaluate_economics(scenarios=[sc], financial=financial, calendar=cal)["scenarios"][0]["financials"]


class MonthlyTouTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        folder = Path(tmp.name).resolve()
        cls.a, cls.b = folder / "load.csv", folder / "pv.csv"
        t0 = datetime(2023, 1, 1)
        measured, inferred = [], []
        for i in range(8760 * 2):
            stamp = t0 + timedelta(minutes=30 * i)
            t = stamp.strftime("%d/%m/%y %H:%M")
            day = 7 <= stamp.hour < 19
            # EToGrid takes precedence over E_Grid; E_User/EFrGrid takes precedence over ratio.
            measured.append([t, 4 if day else 0, 1 if day else -2, 3000, 1 if day else 2])
            # No load column: split positive PV by ratio and bill negative E_Grid as import.
            inferred.append([t, (1000 * stamp.month) if day else -500])
        write_sfi_csv(cls.a, [("EToGrid", "kW"), ("E_Grid", "kW"), ("E_User", "W"),
                              ("EFrGrid", "kW")], measured)
        write_sfi_csv(cls.b, [("E_Grid", "Wh")], inferred)

    def test_full_year_annual_parity_and_month_mapping(self):
        # Portfolio factors scale installations; annual does not divide by sum(weights).
        for paths, weights in (([self.a], [1.]), ([self.a, self.b], [.5, 2.])):
            with self.subTest(paths=paths):
                annual = _settle_multi_csv_year1(paths, weights, _validate_tariff(dict(
                    mode="tou", import_tariff=1, feed_in_tariff=.25, self_consumption_ratio=.5,
                    tou_schedule=RULES)))
                f = projection(dict(BASE, csv_paths=paths, csv_weights=weights))
                self.assertAlmostEqual(f["year1_gross_benefit"], annual["year1_gross_benefit"], delta=1e-6)
                self.assertAlmostEqual(f["year1_energy_kwh"], annual["year1_energy_kwh"], delta=1e-6)
                phase = f["calendar_summary"]["phase_breakdown"][0]
                summary = phase["tou_period_summary"]
                self.assertEqual([r["name"] for r in summary], ["working", "rest", "summer", "default"])
                for p in summary:
                    ref = annual["tou_breakdown"][p["name"]]
                    self.assertAlmostEqual(p["gross_benefit"], ref["export_revenue"] +
                                           ref["avoided_import_savings"], delta=1e-6)
                    self.assertAlmostEqual(p["energy_kwh"], ref["export_kwh"] +
                                           ref["self_consumed_kwh"], delta=1e-6)
                for i, row in enumerate(f["monthly_cashflow_schedule"]):
                    ref = annual["monthly_summary"][(6 + i) % 12]
                    self.assertAlmostEqual(row["gross_benefit"], ref["gross_benefit"], delta=.00501)
                    self.assertEqual(row["effective_tariff"], round(row["gross_benefit"] / row["energy_kwh"], 6))

    def test_cutover_and_affine_roots(self):
        cal = dict(CAL, phases=[dict(mode="feed_in", feed_in_tariff=.4, through="2036-06"),
                                dict(PHASE, tariff_escalation_pct=2)], revenue_deduction_pct=5)
        fin = dict(FIN, project_life_years=25, first_year_degradation_pct=1,
                   annual_degradation_pct=.5, opex_pct_capex=1.5, salvage_value_pct=4)
        sc = dict(BASE, csv_paths=[self.b], csv_weights=[1.])
        f = projection(sc, cal, fin)
        flat, tou = f["calendar_summary"]["phase_breakdown"]
        self.assertEqual((flat["months"], tou["months"]), (60, 240))
        self.assertEqual(flat["effective_tariff"], .38)
        self.assertNotIn("tou_period_summary", flat)
        base = projection(sc)
        for i, row in enumerate(f["monthly_cashflow_schedule"][60:], 60):
            base_month = base["monthly_cashflow_schedule"][i % 12]
            y = i // 12
            self.assertAlmostEqual(row["gross_benefit"], base_month["gross_benefit"] *
                                   .99 * .995 ** y * .95 * 1.02 ** y, delta=1e-6)
            self.assertAlmostEqual(row["energy_kwh"], base_month["energy_kwh"] *
                                   .99 * .995 ** y, delta=1e-6)
        parts = tou["tou_period_summary"]
        for key in ("energy_kwh", "gross_benefit"):
            self.assertAlmostEqual(sum(p[key] for p in parts), tou[key], delta=len(parts) * .005)
        for p in parts:
            self.assertAlmostEqual(p["share_pct"], 100 * p["energy_kwh"] / tou["energy_kwh"], delta=.00501)
        self.assertAlmostEqual(sum(p["share_pct"] for p in parts), 100, delta=.02)
        self.assertEqual(tou["effective_tariff"], round(tou["gross_benefit"] / tou["energy_kwh"], 6))
        at_cost = projection(dict(sc, capex_total=f["break_even_capex"]), cal, fin)
        self.assertAlmostEqual(at_cost["npv"], 0, delta=1e-6)
        for root in (f["break_even_yield_kwh"], 10 * 1600 * f["break_even_pr_pct"] / 100):
            at_yield = projection(dict(sc, csv_weights=[root / base["year1_energy_kwh"]]), cal, fin)
            self.assertAlmostEqual(at_yield["npv"], 0, delta=1e-6)

    def test_required_csv_and_phase_guards(self):
        with self.assertRaisesRegex(ValueError, "calendar TOU phases require full-year hourly CSVs"):
            projection(dict(BASE, annual_yield_kwh=1000), dict(CAL, allow_annual_uniform_split=True))
        for phase in (dict(PHASE, tou_periods=None), dict(PHASE, mode="feed_in"),
                      dict(PHASE, self_consumption_ratio=True)):
            with self.subTest(phase=phase), self.assertRaises(ValueError):
                prepare_calendar(dict(CAL, phases=[phase]), FIN, {}, [])
        with self.assertRaisesRegex(ValueError, "battery_kwh"):
            prepare_calendar(CAL, FIN, {}, [dict(BASE, battery_kwh=1)])

    def test_rule_validation(self):
        valid = validate_phase_tou_periods([dict(hours=[0])], import_tariff=.8, feed_in_tariff=.2, name="p")
        self.assertEqual((valid[0]["name"], valid[0]["import_rate"], valid[0]["export_rate"]),
                         ("period_1", .8, .2))
        for bad in ([], [1], [dict(hours=[24])], [dict(hours=[True])], [dict(hours=[])],
                    [dict(hours=[1], months=[0])], [dict(hours=[0], export_rate=-1)],
                    [dict(hours=[0], import_rate=float("nan"))], [dict(hours=[0], typo=True)],
                    [dict(hours=[1], day_type="holiday")], [dict(hours=[1], months=[True])],
                    [dict(hours=[1]), dict(hours=[1], day_type="weekday", months=[1])],
                    [dict(name="x", hours=[0]), dict(name="x", hours=[1], export_rate=2)]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_phase_tou_periods(bad, import_tariff=1, feed_in_tariff=1, name="p")

    def test_fractional_rates_no_ratio_and_zero_energy_period(self):
        # A night-only import can have negative benefit without any PV energy.
        day = list(range(7, 19))
        rules = [dict(name="night", hours=[h for h in range(24) if h not in day]),
                 dict(name="day", hours=day)]
        args = dict(tou_periods=rules, import_tariff=.123456789, feed_in_tariff=.234567891,
                    self_consumption_ratio=None)
        profile = settle_monthly_tou_profile([self.b], None, **args)
        self.assertEqual(profile["period_order"], ["night", "day"])
        self.assertTrue(profile["warnings"])
        for m, row in enumerate(profile["monthly_periods"], 1):
            days = (datetime(2023 + int(m == 12), m % 12 + 1, 1) - datetime(2023, m, 1)).days
            day_kwh = days * 24 * m
            night_kwh = days * 24 * .5
            self.assertEqual(row["day"][0], day_kwh)
            self.assertEqual(row["night"][0], 0)
            self.assertAlmostEqual(row["day"][1], day_kwh * args["feed_in_tariff"], delta=1e-8)
            self.assertAlmostEqual(row["night"][1], -night_kwh * args["import_tariff"], delta=1e-8)
            self.assertAlmostEqual(profile["monthly_revenue"][m-1],
                                   day_kwh * args["feed_in_tariff"] - night_kwh * args["import_tariff"],
                                   delta=1e-8)
        f = projection(dict(BASE, csv_path=self.b), dict(CAL, phases=[dict(mode="tou", **args)]))
        night = f["calendar_summary"]["phase_breakdown"][0]["tou_period_summary"][0]
        self.assertEqual(night["share_pct"], 0.)
        self.assertIsNone(night["effective_rate"])

    def test_partial_profile_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder).resolve() / "tiny.csv"
            write_sfi_csv(path, [("E_Grid", "kWh")], [["01/01/23 00:00", 0], ["01/01/23 01:00", 0]])
            with self.assertRaisesRegex(ValueError, "full-year hourly CSVs"):
                settle_monthly_tou_profile([path], None, tou_periods=RULES, import_tariff=1,
                                           feed_in_tariff=.25, self_consumption_ratio=None)
