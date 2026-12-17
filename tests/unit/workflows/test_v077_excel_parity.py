"""Regression coverage for frozen financial view -> XLSX."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

from openpyxl import load_workbook

from pvsyst_auto.contracts.reporting import ReportFinancialModel, ReportFinancialScenario
from pvsyst_auto.engineering.economics import evaluate_economics
from pvsyst_auto.workflows.excel_report import generate_excel_workbook


class ExcelParity(unittest.TestCase):
    def setUp(self):
        self.primary = dict(label="PV", installed_dc_kw=10, capex_total=500,
                            stats=dict(annual_e_grid_kwh=12000, monthly_kwh=[1000] * 12,
                                       monthly_pr_pct=[80] * 12))
        self.pv = ReportFinancialScenario("PV", 1, True, annual_yield_kwh=12000, capex_total=500,
                                          npv=250, lcoe=0.1, irr_pct=8, simple_payback_years=5,
                                          compare_to="Base")
        self.base = replace(self.pv, label="Base", rank=2, compare_to=None, npv=100)
        self.model = ReportFinancialModel(primary_label="PV", scenarios=(self.base, self.pv))

    def export(self, model=None):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "parity.xlsx"
            ranking = [dict(label=sc.label, rank=sc.rank, npv=sc.npv, irr_pct=sc.irr_pct,
                            lcoe=sc.lcoe, simple_payback_years=sc.simple_payback_years)
                       for sc in sorted(model.scenarios, key=lambda s: s.rank)] if model else None
            result = generate_excel_workbook(
                output_path=path, title="Parity", language="en", parsed_scenarios=[self.primary],
                primary=self.primary, econ_result=None, financial={"project_life_years": 2},
                financial_model=model, display_ranking=ranking,
            )
            book = load_workbook(path)
            self.assertEqual(result["excel_sheets"], book.sheetnames)
            return book

    def test_named_baselines_follow_display_order(self):
        for model in (self.model, replace(self.model, default_baseline_label="Base",
                                          scenarios=(replace(self.pv, compare_to=None), self.base))):
            sheet = self.export(model)["Scenario_Compare"]
            self.assertEqual(sheet["J2"].value, "Base")
            self.assertEqual(sheet["B3"].value, "Base")
            self.assertIn("F2-$F$3", sheet["I2"].value)
            self.assertNotIn("$F$2", sheet["I2"].value)

    def test_individual_gate_overrides_unmasked_ranking(self):
        for change in (dict(gate_status="red"), dict(eligible_for_headline=False)):
            bad = replace(self.pv, label="Rejected", rank=3, **change)
            sheet = self.export(replace(self.model, scenarios=(self.pv, bad, self.base)))["Scenario_Compare"]
            for column in "EFGH":
                self.assertIsInstance(sheet[column + "2"].value, (int, float))
                self.assertIsInstance(sheet[column + "3"].value, (int, float))
                self.assertIn("BLOCKED", sheet[column + "4"].value)
            self.assertIn("BLOCKED", sheet["I4"].value)

    def test_annual_formulas_unchanged(self):
        before = self.export()
        after = self.export(self.model)
        for tab in ("Assumptions", "Cashflow", "Monthly_Energy", "Sensitivity"):
            def formulas(book):
                return {c.coordinate: c.value for row in book[tab] for c in row if c.data_type == "f"}
            self.assertEqual(formulas(before), formulas(after))
            if tab == "Cashflow":
                self.assertTrue(any("NPV(" in f for f in formulas(after).values()))

    def test_monthly_evaluator_values(self):
        calendar = dict(commissioning_month="2025-11", end_month="2026-02",
                        allow_annual_uniform_split=True, phases=[
                            dict(label="=First", through="2025-12", feed_in_tariff=0.13579),
                            dict(label="Second", feed_in_tariff=0.17891),
                        ])
        source = dict(label="PV", installed_dc_kw=10, annual_yield_kwh=12001,
                      capex_total=500, reference_ghi_kwh_m2=1500)
        result = evaluate_economics(scenarios=[source], calendar=calendar)
        fin = result["scenarios"][0]["financials"]
        summary = fin["calendar_summary"]
        keys = ("break_even_capex", "break_even_yield_kwh", "break_even_pr_pct")
        sc = replace(self.pv, monthly_cashflows=tuple(fin["monthly_cashflow_schedule"]),
                     phase_subtotals=tuple(summary["phase_breakdown"]),
                     break_even={key: fin[key] for key in keys}, delta_npv=12.123456789)
        book = self.export(replace(self.model, scenarios=(sc, self.base), is_monthly_calendar=True,
                                   calendar_meta=summary))
        self.assertNotIn("Cashflow", book.sheetnames)
        self.assertEqual(book["Scenario_Compare"]["I2"].value, sc.delta_npv)
        for sheet in book:
            self.assertFalse(any(c.data_type == "f" for row in sheet for c in row))
        monthly = book["Monthly_Schedule"]
        self.assertIn("Evaluator-derived", monthly["A1"].value)
        self.assertEqual(monthly["B2"].value, "2025-11")
        self.assertEqual(monthly["D2"].value, "2026-02")
        for i, row in enumerate(sc.monthly_cashflows, 4):
            self.assertEqual(monthly.cell(i, 2).value, row["calendar_month"])
            self.assertEqual(monthly.cell(i, 3).value, row["phase"])
            for j, key in enumerate(("energy_kwh", "gross_benefit", "opex", "net_cashflow",
                                     "cumulative_cashflow", "discounted_cashflow",
                                     "cumulative_discounted_cashflow"), 4):
                self.assertAlmostEqual(monthly.cell(i, j).value, row[key], places=10)
        for i, phase in enumerate(sc.phase_subtotals, 4):
            for j, key in enumerate(("energy_kwh", "gross_benefit"), 7):
                self.assertAlmostEqual(book["Phase_Subtotals"].cell(i, j).value, phase[key], places=10)
        for j, key in enumerate(keys, 3):
            self.assertAlmostEqual(book["Break_Even"].cell(4, j).value, fin[key], places=10)
