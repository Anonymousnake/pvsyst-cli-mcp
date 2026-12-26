"""Regression tests for v0.77.0 unified financial report model, HTML & Excel parity."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from openpyxl import load_workbook

from pvsyst_auto.workflows.report import generate_report
from tests.unit.workflows.test_report import _write_report_csv


class V077ReportFinanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "Results").mkdir()

    def _report(self, name, scenarios, financial, **options):
        result = generate_report(workspace=self.root, title=name, output_name=f"{name}.html",
                                 excel_output_name=f"{name}.xlsx", language="en", scenarios=scenarios,
                                 financial=financial, **options)
        workbook = load_workbook(result["excel_report_path"], data_only=False)
        self.addCleanup(workbook.close)
        return result, Path(result["report_path"]).read_text(encoding="utf-8"), workbook

    def _scenario(self, label, kw, cost, pr=0.82, **options):
        csv = _write_report_csv(self.root / "Results" / f"{label}.csv", scale=kw / 100, pr=pr)
        return dict(label=label, csv_name=csv.name, installed_dc_kw=kw, capex_total=cost, **options)

    def test_monthly_calendar_phased_html_and_excel_parity(self):
        calendar = {
            "commissioning_month": "2026-07",
            "end_month": "2036-03",
            "discounting": "month_end",
            "phases": [
                {"label": "FiT_2033", "through": "2033-12", "mode": "feed_in", "feed_in_tariff": 3.0},
                {"label": "Post_FiT", "mode": "self_consumption_flat", "import_tariff": 1.6, "feed_in_tariff": 0.4, "self_consumption_ratio": 0.8},
            ],
        }
        scenarios = [
            self._scenario("Expanded", 25, 180000, compare_to="Baseline", reference_ghi_kwh_m2=1460),
            self._scenario("Baseline", 20, 140000, reference_ghi_kwh_m2=1460),
        ]
        financial = dict(currency="HKD", discount_rate_pct=6, opex_fixed_annual=2000, upfront_opex=5000)
        result, html, book = self._report("phased", scenarios, financial, calendar=calendar)
        self.assertTrue(result["is_monthly_calendar"])
        for marker in ("FiT_2033", "Post_FiT", "2026-07", "2036-03", "Break-Even CAPEX", "-185000", "-145000"):
            self.assertIn(marker, html)
        self.assertEqual(book.sheetnames, ["Monthly_Schedule", "Phase_Subtotals", "Break_Even", "Scenario_Compare"])
        compare = book["Scenario_Compare"]
        row = next(cell.row for cell in compare["B"] if cell.value == "Expanded")
        self.assertEqual(compare.cell(row, 10).value, "Baseline")
        self.assertIsNotNone(compare.cell(row, 9).value)

    def test_bess_verified_selected_and_withheld_and_red_scenario_parity(self):
        def candidate(label, capacity, gross, npv):
            native = dict(year1_gross_benefit=gross, npv=npv)
            return dict(label=label, strategy="tou", bess_kwh=capacity, pcs_kw=capacity / 2, npv=npv,
                        accounting_breakdown={"pvsyst_native_pv_only": native})

        screening = candidate("Screen_500kWh", 500, 99999, 888888)
        verified = candidate("Verified_200kWh", 200, 45678, 321000)
        good = self._scenario("Good", 20, 100000)
        bad = self._scenario("BadPR", 20, 90000, pr=0.15)
        for scope, recommendation, scenarios in (
            ("verified", dict(metric_source="calculated_from_native_csv",
                              selected=dict(label="Verified_200kWh", npv=321000)), [good, bad]),
            ("withheld", dict(selected=None, reason="no_comparable_storage"), [good]),
        ):
            with self.subTest(scope=scope):
                bess = dict(best=screening, candidates=[screening, verified],
                            recommendation=dict(scope=scope, **recommendation))
                _, html, book = self._report(
                    scope, scenarios, dict(currency="USD", discount_rate_pct=6, upfront_opex=2500),
                    tariff=dict(mode="feed_in", feed_in_tariff=0.5), bess_optimization=bess,
                )
                self.assertNotIn("99,999", html)
                if scope == "withheld":
                    self.assertIn("withheld", html.lower())
                    continue
                for marker in ("Verified_200kWh", "45,678", "BLOCKED"):
                    self.assertIn(marker, html)
                compare = book[book.sheetnames[3]]
                rows = {cell.value: cell.row for cell in compare["B"]}
                self.assertEqual(compare.cell(rows["BadPR"], 1).value, "BLOCKED")
                self.assertIsInstance(compare.cell(rows["Good"], 6).value, (int, float))


if __name__ == "__main__":
    unittest.main()
