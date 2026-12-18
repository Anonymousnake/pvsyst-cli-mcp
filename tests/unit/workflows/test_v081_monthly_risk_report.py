"""Regression coverage for evaluator-only monthly risk presentation."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from openpyxl import load_workbook

from pvsyst_auto.workflows._excel_monthly import monthly_workbook
from pvsyst_auto.workflows._report_finance import build_report_financial_model, render_monthly_calendar_html


class MonthlyRiskReportTests(unittest.TestCase):
    def setUp(self):
        self.label = "=CMD()"
        self.factor = "=CMD()<script>"
        self.levels = {
            key: dict(annual_yield_kwh=1000 - i, npv=123.45 - i, irr_pct=None,
                      lcoe=0.0123, simple_payback_years=3.25)
            for i, key in enumerate(("P50", "P75", "P90", "P99"))
        }
        self.sens = dict(variation_pct=15, base={"npv": 100.25}, factors=[
            dict(factor=self.factor, low={"npv": 50.5}, high={"npv": 140.5}, npv_swing=90)])
        self.good = dict(label=self.label, financials={"calendar_summary": {"total_months": 12}},
                         sensitivity=self.sens, p50_p90={"financials": self.levels})
        self.bad = dict(self.good, label="Diagnostic", sensitivity=dict(
            self.sens, factors=[dict(self.sens["factors"][0], factor="blocked-factor")]),
            p50_p90={"financials": {"P50": {"npv": 789123}}})
        self.model = self.build()

    def build(self, suppress=False):
        return build_report_financial_model({"scenarios": [self.good, self.bad]}, parsed_scenarios=[],
                                           sc_red_labels={"Diagnostic"}, suppress_econ=suppress)

    def workbook(self, model):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name).resolve() / "risk.xlsx"
        meta = monthly_workbook(path, "en", model, None, [])
        with path.open("rb") as stream:
            wb = load_workbook(stream, data_only=False)
        self.addCleanup(wb.close)
        self.assertEqual(meta["excel_sheets"], wb.sheetnames)
        return wb

    def test_model_gates(self):
        good, bad = self.model.scenarios
        self.assertEqual(good.sensitivity, self.sens)
        self.assertEqual(good.p50_p90, {"financials": self.levels})
        for sc in (bad, *self.build(suppress=True).scenarios):
            self.assertIsNone(sc.sensitivity)
            self.assertIsNone(sc.p50_p90)
            self.assertNotIn("sensitivity", sc.raw_scenario)
            self.assertNotIn("p50_p90", sc.raw_scenario)

    def test_html(self):
        for lang, titles in (("zh", ("概率发电与财务指标 (P50 / P75 / P90)", "月度现金流单因素敏感性汇总")),
                             ("en", ("Probabilistic Exceedance (P50 / P75 / P90)",
                                     "Monthly Calendar Sensitivity Summary"))):
            page = render_monthly_calendar_html(self.model, language=lang)
            for s in (*titles, "&lt;script&gt;", "P99", "123.45", "0.0123", "140.50"):
                self.assertIn(s, page)
            for s in ("<script>", "blocked-factor", "789,123", "789123"):
                self.assertNotIn(s, page)

    def test_excel(self):
        wb = self.workbook(self.model)
        for name, first, columns, expected in (
            ("Sensitivity", "Factor", ["Variation (%)", "Low NPV", "Base NPV", "High NPV", "NPV Swing"],
             [(self.label, self.factor, 15, 50.5, 100.25, 140.5, 90)]),
            ("P50_P90", "Level", ["Yield (kWh)", "NPV", "IRR (%)", "LCOE", "Simple payback (yr)"],
             [(self.label, level, 1000 - i, 123.45 - i, None, 0.0123, 3.25)
              for i, level in enumerate(self.levels)]),
        ):
            ws = wb[name]
            rows = list(ws.iter_rows(min_row=3, max_col=7, values_only=True))
            self.assertEqual(rows[0], ("Scenario", first, *columns))
            self.assertEqual(rows[1:], expected)
            self.assertFalse(any(c.data_type == "f" for row in ws for c in row))

    def test_no_data_or_blocked(self):
        sc = self.model.scenarios[0]
        for masked in (replace(sc, sensitivity=None, p50_p90=None), replace(sc, gate_status="red"),
                       replace(sc, eligible_for_headline=False)):
            model = replace(self.model, scenarios=(masked,))
            page = render_monthly_calendar_html(model, language="en")
            self.assertNotIn("Monthly Calendar Sensitivity Summary", page)
            self.assertNotIn("Probabilistic Exceedance", page)
            self.assertEqual(self.workbook(model).sheetnames, [
                "Monthly_Schedule", "Phase_Subtotals", "Break_Even", "Scenario_Compare"])
