"""Regression coverage for v0.83 calendar load and demand report parity."""
from dataclasses import replace
import unittest

from pvsyst_auto.workflows._report_finance import (
    build_report_financial_model,
    render_monthly_calendar_html,
)
from tests.unit.workflows.test_v080_monthly_tou_report import _monthly_workbook


def load_scenarios():
    phase = '=Phase("<x>")'
    load = dict(csv_name='=LOAD("<script>")', annual_load_kwh=12000, year1_self_consumed_kwh=4500,
                year1_exported_kwh=5500, year1_self_consumption_pct=37.5,
                phase_breakdown=[dict(label=phase, self_consumed_kwh=2000)])
    demand = dict(baseline_peak_kw=65, post_pv_peak_kw=40, demand_rate_per_kw_month=18,
                  year1_demand_savings=5400, phase_breakdown=[dict(label=phase, demand_savings=2500)])
    allowed = dict(total_months=12, load_profile_summary=load, demand_charge_summary=demand)
    blocked = dict(load_profile_summary=dict(csv_name="secret-load.csv", annual_load_kwh=999999,
                                             year1_self_consumed_kwh=999999),
                   demand_charge_summary=dict(year1_demand_savings=888888))
    return [dict(label='=GOOD("<good>")', financials=dict(calendar_summary=allowed)),
            dict(label="Blocked", financials=dict(calendar_summary=blocked))]


class MonthlyLoadProfileReportTests(unittest.TestCase):
    def test_model_and_html_gate(self):
        scenarios = load_scenarios()
        model = build_report_financial_model({"scenarios": scenarios}, parsed_scenarios=[], sc_red_labels={"Blocked"})
        good, bad = model.scenarios
        calendar = scenarios[0]["financials"]["calendar_summary"]
        for field in ("load_profile_summary", "demand_charge_summary"):
            self.assertEqual(getattr(good, field), calendar[field])
            self.assertIsNone(getattr(bad, field))
            self.assertNotIn(field, bad.raw_scenario["financials"]["calendar_summary"])

        titles = ("Load Self-Consumption", "Demand-Charge Savings")
        for eligible in (True, False):
            with self.subTest(eligible=eligible):
                view = model if eligible else replace(model, scenarios=(bad,))
                page = render_monthly_calendar_html(view, language="en")
                book = _monthly_workbook(self, view)
                for title in titles:
                    self.assertEqual(title in page, eligible)
                self.assertEqual("Load_Self_Consumption" in book.sheetnames, eligible)
                for value in ("<script>", "secret-load.csv", "999,999.00", "888,888.00"):
                    self.assertNotIn(value, page)
                if eligible:
                    for value in ("12,000.00", "4,500.00", "5,400.00", "&lt;script&gt;"):
                        self.assertIn(value, page)
                    sheet = book["Load_Self_Consumption"]
                    self.assertEqual(sheet["A4"].value, scenarios[0]["label"])
                    self.assertEqual(sheet["C4"].value, calendar["load_profile_summary"]["csv_name"])
                    self.assertTrue(any(cell.value == 5400 for row in sheet for cell in row))


if __name__ == "__main__":
    unittest.main()
