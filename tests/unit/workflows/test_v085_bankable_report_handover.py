"""v0.85 bankable report and redacted handover contract tests."""
from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from openpyxl import load_workbook

from pvsyst_auto.contracts.reporting import ReportFinancialModel, ReportFinancialScenario
from pvsyst_auto.workflows._excel_monthly import monthly_workbook
from pvsyst_auto.workflows._handover_documents import engineering_documents
from pvsyst_auto.workflows._report_finance import (
    build_report_financial_model,
    render_monthly_calendar_html,
)


class _Inventory:
    def __init__(self):
        self.coverage = []

    def note(self, role, required, state, *, relative=None, reason=None):
        self.coverage.append({"role": role, "required": required, "state": state})

    def document(self, role, relative):
        self.note(role, False, "included")


class BankableReportHandoverTests(unittest.TestCase):
    def setUp(self):
        self.green = {
            "label": "Bankable",
            "financials": {
                "calendar_summary": {
                    "total_months": 12,
                    "phase_breakdown": [{"label": "TOU", "mode": "tou", "energy_kwh": 100}],
                    "load_profile_summary": {
                        "csv_name": "load.csv", "annual_load_kwh": 12000,
                        "year1_self_consumed_kwh": 4500,
                    },
                    "demand_charge_summary": {
                        "billing_mode": "compare", "recommended_mode": "demand",
                        "capacity_rate_per_kva_month": 28.0,
                        "contract_capacity_kva": 220.0,
                        "year1_demand_savings": 5400.0,
                    },
                },
                "financing_summary": {"min_dscr": 1.35, "equity_irr_pct": 14.2},
                "tax_summary": {"total_cit": 1800.0, "total_vat": 900.0},
            },
        }
        self.red = {
            "label": "Blocked",
            "gate_status": "red",
            "financials": {
                "financing_summary": {"min_dscr": 0.01},
                "tax_summary": {"total_cit": 999999.0},
                "calendar_summary": {
                    "load_profile_summary": {"annual_load_kwh": 999999.0},
                    "demand_charge_summary": {"year1_demand_savings": 888888.0},
                },
            },
        }

    def _model(self):
        return build_report_financial_model(
            {"scenarios": [self.green, self.red], "currency": "USD"},
            parsed_scenarios=[], sc_red_labels={"Blocked"},
        )

    def test_red_gate_masks_financing_tax_and_html_is_bilingual(self):
        model = self._model()
        good, bad = model.scenarios
        self.assertEqual(good.financing_summary["min_dscr"], 1.35)
        self.assertEqual(good.tax_summary["total_cit"], 1800.0)
        self.assertIsNone(bad.financing_summary)
        self.assertIsNone(bad.tax_summary)
        self.assertNotIn("999999", json.dumps(bad.raw_scenario))
        for language, title in (("en", "Financing & Tax Summary"), ("zh", "融资与税务摘要")):
            page = render_monthly_calendar_html(model, language=language)
            self.assertIn(title, page)
            self.assertIn("Billing mode" if language == "en" else "计费模式", page)
            self.assertIn("BLOCKED" if bad.financing_summary else "Bankable", page)
            self.assertNotIn("999,999", page)

    def test_static_sheets_are_relevant_safe_and_blocked(self):
        blocked = ReportFinancialScenario(
            "Blocked", 1, False, gate_status="red",
            financing_summary={"min_dscr": 0.1}, tax_summary={"total_cit": 8.0},
        )
        model = ReportFinancialModel(
            currency="USD", is_monthly_calendar=True,
            scenarios=(self._model().scenarios[0], blocked),
        )
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "bankable.xlsx"
            monthly_workbook(path, "en", model, None, [])
            wb = load_workbook(path, data_only=False)
            try:
                self.assertIn("Debt_And_Tax", wb.sheetnames)
                self.assertIn("Load_Self_Consumption", wb.sheetnames)
                debt = wb["Debt_And_Tax"]
                self.assertTrue(any(c.value == "BLOCKED (Diagnostic Only)" for row in debt for c in row))
                self.assertFalse(any(c.data_type == "f" for row in debt for c in row))
                load = wb["Load_Self_Consumption"]
                headers = [c.value for c in load[3]]
                self.assertIn("Billing mode", headers)
                self.assertIn("Capacity rate", headers)
                self.assertIn("compare", [c.value for row in load for c in row])
            finally:
                wb.close()

    def test_handover_projects_orientations_and_finance_without_paths(self):
        result = {
            "status": "completed",
            "auto_layout_summary": {
                "multi_orientation": True, "orientation_count": 3,
                "orientations": [
                    {"name": "South", "modules": 20, "azimuth_deg": 0},
                    {"name": "East", "modules": 10, "azimuth_deg": -90},
                ],
            },
            "financials": {
                "financing_summary": {"min_dscr": 1.4},
                "tax_summary": {"total_cit": 20},
            },
        }
        inventory = _Inventory()
        docs = engineering_documents(
            inventory, {"project": "P", "variant": "V", "design_digest": "d"},
            result, {}, [], {},
        )
        summary = json.loads(docs["engineering/summary.json"].decode("utf-8"))["engineering_summary"]
        physical = json.loads(docs["engineering/physical.json"].decode("utf-8"))["physical_inventory"]
        self.assertEqual(summary["orientation_count"], 3)
        self.assertEqual(physical["orientations"][1]["modules"], 10)
        self.assertEqual(summary["financing_summary"]["min_dscr"], 1.4)
        self.assertEqual(summary["tax_summary"]["total_cit"], 20)
        self.assertNotIn("C:", json.dumps({k: v.decode("utf-8") for k, v in docs.items()}))
