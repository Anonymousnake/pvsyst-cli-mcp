"""Static rendering of evaluator-provided phased tariff data."""
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from openpyxl import load_workbook

from pvsyst_auto.contracts.reporting import ReportFinancialModel, ReportFinancialScenario
from pvsyst_auto.workflows._excel_monthly import monthly_workbook
from pvsyst_auto.workflows._report_finance import render_monthly_calendar_html


def _monthly_workbook(test: unittest.TestCase, model: ReportFinancialModel):
    with TemporaryDirectory() as tmp:
        path = Path(tmp).resolve() / "calendar.xlsx"
        meta = monthly_workbook(path, "en", model, None, [])
        with path.open("rb") as stream:
            wb = load_workbook(stream, data_only=False)
    test.addCleanup(wb.close)
    test.assertEqual(meta["excel_sheets"], wb.sheetnames)
    return wb


class MonthlyTouReportTests(unittest.TestCase):
    def setUp(self):
        self.period = dict(name='=HYPERLINK("<script>")', energy_kwh=7.5, share_pct=37.5,
                           effective_rate=0.4567, gross_benefit=3.43)
        self.tou = dict(label='=SUM(3)<phase>', mode="tou", energy_kwh=20,
                        gross_benefit=8, effective_tariff=0.4012, tou_period_summary=[self.period])
        self.flat = dict(label="Initial phase", mode="feed_in", energy_kwh=10, gross_benefit=2)
        self.good = ReportFinancialScenario(
            "=SUM(1)<site>", 1, True, phase_subtotals=(self.flat, self.tou),
            monthly_cashflows=({"effective_tariff": 0.3456},))
        secret = dict(self.tou, label="private phase", tou_period_summary=[
            dict(self.period, name="private period")])
        self.bad = ReportFinancialScenario("Blocked site", 2, False, gate_status="red",
                                           phase_subtotals=(secret,))
        self.model = ReportFinancialModel(currency="X<currency>", is_monthly_calendar=True,
                                          scenarios=(self.good, self.bad))

    def test_bilingual_html(self):
        for lang, title, mode, avg in (("zh", "分阶段峰谷电价明细", "峰谷分时 (TOU)", "综合电价"),
                                       ("en", "Phased TOU Period Breakdown", "TOU", "Avg Rate")):
            with self.subTest(lang=lang):
                html = render_monthly_calendar_html(self.model, language=lang)
                for value in (title, mode, avg, "7.5", "37.50", "0.4567", "3.43", "0.4012",
                              "0.2000", "&lt;site&gt;", "&lt;phase&gt;", "&lt;script&gt;",
                              "X&lt;currency&gt;/kWh", "BLOCKED"):
                    self.assertIn(value, html)
                for value in ("<script>", "<phase>", "<site>", "<currency>", "private period", "private phase"):
                    self.assertNotIn(value, html)

    def test_static_excel(self):
        wb = _monthly_workbook(self, self.model)
        self.assertEqual(wb.sheetnames, ["Monthly_Schedule", "Phase_Subtotals", "TOU_Periods",
                                         "Break_Even", "Scenario_Compare"])
        period = wb["TOU_Periods"]
        self.assertEqual([c.value for c in period[3]][:7], [
            "Scenario", "Phase", "Period", "Yield (kWh)", "Share (%)", "Effective rate", "Revenue"])
        self.assertEqual([c.value for c in period[4]][:7], [
            self.good.label, self.tou["label"], self.period["name"], 7.5, 37.5, 0.4567, 3.43])
        self.assertEqual(period.max_row, 4)
        self.assertEqual(wb["Phase_Subtotals"].max_row, 5)
        self.assertEqual(wb["Phase_Subtotals"]["I4"].value, 0.2)
        self.assertEqual(wb["Phase_Subtotals"]["I5"].value, 0.4012)
        self.assertEqual(wb["Monthly_Schedule"]["K4"].value, 0.3456)
        for sheet in ("Phase_Subtotals", "TOU_Periods"):
            self.assertFalse(any(c.data_type == "f" for row in wb[sheet] for c in row))

    def test_legacy_schedule_and_blocked_only_periods(self):
        zero = dict(self.flat, energy_kwh=0)
        for scenarios in ((replace(self.good, phase_subtotals=(zero,), monthly_cashflows=({},)),),
                          (self.bad,)):
            model = replace(self.model, scenarios=scenarios)
            self.assertNotIn("Phased TOU Period Breakdown", render_monthly_calendar_html(model, language="en"))
            wb = _monthly_workbook(self, model)
            self.assertEqual(wb.sheetnames, ["Monthly_Schedule", "Phase_Subtotals",
                                             "Break_Even", "Scenario_Compare"])
            self.assertIsNone(wb["Phase_Subtotals"]["I4"].value)
            self.assertIsNone(wb["Monthly_Schedule"]["K3"].value)
