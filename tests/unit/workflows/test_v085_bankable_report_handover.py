"""v0.85 bankable report and redacted handover contract tests."""
from __future__ import annotations

import json
from dataclasses import replace
import unittest
from unittest.mock import Mock

from pvsyst_auto.workflows._handover_documents import engineering_documents
from pvsyst_auto.workflows._report_finance import (
    build_report_financial_model,
    render_monthly_calendar_html,
)
from tests.unit.workflows.test_v080_monthly_tou_report import _monthly_workbook
from tests.unit.workflows.test_v083_load_profile_report import load_scenarios


class BankableReportHandoverTests(unittest.TestCase):
    def test_red_gate_masks_financing_tax_and_html_is_bilingual(self):
        green, red = load_scenarios()
        green["label"] = "Bankable"
        green["financials"].update(financing_summary=dict(min_dscr=1.35, equity_irr_pct=14.2),
                                   tax_summary=dict(total_cit=1800, total_vat=900))
        calendar = green["financials"]["calendar_summary"]
        calendar["phase_breakdown"] = [dict(label="TOU", mode="tou", energy_kwh=100)]
        calendar["demand_charge_summary"].update(billing_mode="compare", recommended_mode="demand",
                                                  capacity_rate_per_kva_month=28, contract_capacity_kva=220)
        red["gate_status"] = "red"
        red["financials"].update(financing_summary=dict(min_dscr=0.01), tax_summary=dict(total_cit=999999))
        model = build_report_financial_model({"scenarios": [green, red], "currency": "USD"},
                                             parsed_scenarios=[], sc_red_labels={"Blocked"})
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
            self.assertIn("Bankable", page)
            self.assertNotIn("999,999", page)

        blocked = replace(bad, gate_status="red", eligible_for_headline=False,
                          financing_summary={"min_dscr": 0.1}, tax_summary={"total_cit": 8.0})
        wb = _monthly_workbook(self, replace(model, scenarios=(good, blocked)))
        debt = wb["Debt_And_Tax"]
        self.assertTrue(any(cell.value == "BLOCKED (Diagnostic Only)" for row in debt for cell in row))
        load = wb["Load_Self_Consumption"]
        headers = [cell.value for cell in load[3]]
        self.assertIn("Billing mode", headers)
        self.assertIn("Capacity rate", headers)
        self.assertIn("compare", [cell.value for row in load for cell in row])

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
        docs = engineering_documents(
            Mock(), {"project": "P", "variant": "V", "design_digest": "d"},
            result, {}, [], {},
        )
        summary = json.loads(docs["engineering/summary.json"].decode("utf-8"))["engineering_summary"]
        physical = json.loads(docs["engineering/physical.json"].decode("utf-8"))["physical_inventory"]
        self.assertEqual(summary["orientation_count"], 3)
        self.assertEqual(physical["orientations"][1]["modules"], 10)
        self.assertEqual(summary["financing_summary"]["min_dscr"], 1.4)
        self.assertEqual(summary["tax_summary"]["total_cit"], 20)
        self.assertNotIn("C:", json.dumps({k: v.decode("utf-8") for k, v in docs.items()}))
