"""Regression coverage for v0.83 calendar load and demand report parity."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from openpyxl import load_workbook

from pvsyst_auto.workflows._excel_monthly import monthly_workbook
from pvsyst_auto.workflows._report_finance import (
    build_report_financial_model,
    render_monthly_calendar_html,
)


class MonthlyLoadProfileReportTests(unittest.TestCase):
    def setUp(self):
        self.load = {
            "csv_name": '=LOAD("<script>")',
            "annual_load_kwh": 12000.0,
            "year1_self_consumed_kwh": 4500.0,
            "year1_exported_kwh": 5500.0,
            "year1_self_consumption_pct": 37.5,
            "phase_breakdown": [
                {"label": '=Phase("<x>")', "self_consumed_kwh": 2000.0},
            ],
        }
        self.demand = {
            "baseline_peak_kw": 65.0,
            "post_pv_peak_kw": 40.0,
            "demand_rate_per_kw_month": 18.0,
            "year1_demand_savings": 5400.0,
            "phase_breakdown": [
                {"label": '=Phase("<x>")', "demand_savings": 2500.0},
            ],
        }
        self.good = {
            "label": '=GOOD("<good>")',
            "financials": {
                "calendar_summary": {
                    "total_months": 12,
                    "load_profile_summary": self.load,
                    "demand_charge_summary": self.demand,
                }
            },
        }
        self.bad = {
            "label": "Blocked",
            "financials": {
                "calendar_summary": {
                    "load_profile_summary": {
                        "csv_name": "secret-load.csv",
                        "year1_self_consumed_kwh": 999999.0,
                    },
                    "demand_charge_summary": {
                        "year1_demand_savings": 888888.0,
                    },
                }
            },
        }
        self.model = build_report_financial_model(
            {"scenarios": [self.good, self.bad]},
            parsed_scenarios=[],
            sc_red_labels={"Blocked"},
        )

    def workbook(self, model):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "load.xlsx"
        meta = monthly_workbook(path, "en", model, None, [])
        with path.open("rb") as stream:
            wb = load_workbook(stream, data_only=False)
        self.addCleanup(wb.close)
        self.assertEqual(meta["excel_sheets"], wb.sheetnames)
        return wb

    def test_model_and_html_gate(self):
        good, bad = self.model.scenarios
        self.assertEqual(good.load_profile_summary, self.load)
        self.assertEqual(good.demand_charge_summary, self.demand)
        self.assertIsNone(bad.load_profile_summary)
        self.assertIsNone(bad.demand_charge_summary)
        self.assertNotIn(
            "load_profile_summary",
            bad.raw_scenario["financials"]["calendar_summary"],
        )

        page = render_monthly_calendar_html(self.model, language="en")
        for value in (
            "Load Self-Consumption", "Demand-Charge Savings",
            "12,000.00", "4,500.00", "5,400.00", "&lt;script&gt;",
        ):
            self.assertIn(value, page)
        for value in ("<script>", "secret-load.csv", "999,999.00", "888,888.00"):
            self.assertNotIn(value, page)

    def test_excel_static_sheet_and_formula_safe(self):
        wb = self.workbook(self.model)
        self.assertIn("Load_Self_Consumption", wb.sheetnames)
        ws = wb["Load_Self_Consumption"]
        self.assertEqual(ws["A4"].value, self.good["label"])
        self.assertEqual(ws["C4"].value, self.load["csv_name"])
        self.assertFalse(any(c.data_type == "f" for row in ws for c in row))
        self.assertTrue(any(c.value == 5400.0 for row in ws for c in row))

    def test_no_eligible_load_data(self):
        blocked = self.model.scenarios[1]
        model = self.model.__class__(currency=self.model.currency, is_monthly_calendar=True,
                                     scenarios=(blocked,))
        page = render_monthly_calendar_html(model, language="en")
        self.assertNotIn("Load Self-Consumption", page)
        self.assertNotIn("Demand-Charge Savings", page)
        self.assertNotIn("Load_Self_Consumption", self.workbook(model).sheetnames)


if __name__ == "__main__":
    unittest.main()
