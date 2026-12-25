"""v0.84 delivery audit-ledger projection and redaction tests."""
from __future__ import annotations

import json
import unittest

from pvsyst_auto.workflows._handover_documents import engineering_documents, safe_evidence


class _Inventory:
    def __init__(self):
        self.coverage = []

    def note(self, role, required, state, *, relative=None, reason=None):
        row = {"role": role, "required": required, "state": state}
        if relative is not None:
            row["relative"] = relative
        if reason is not None:
            row["reason"] = reason
        self.coverage.append(row)

    def document(self, role, relative):
        self.note(role, False, "included", relative=relative)


def _documents(result):
    inventory = _Inventory()
    docs = engineering_documents(
        inventory,
        {"project": "V084", "variant": "VC0", "design_digest": "digest"},
        result,
        {},
        [],
        {},
    )
    return inventory, {
        name: json.loads(data.decode("utf-8"))
        for name, data in docs.items()
    }


class HandoverAuditProjectionTests(unittest.TestCase):
    def test_legacy_nested_source_material_is_not_delivered(self):
        detail = {
            "customerId": 41, "Customer-ID": None, "customer.id": "private fragment",
            "sourceText": "private fragment", "description": "arbitrary pasted excerpt",
            "note": "Survey: RAW_SOURCE_PAYLOAD: private fragment",
            "values": ["source_text=private fragment", {"customerID": 42}, "customerId=43", "raw source: private fragment"],
            "OMIT_EXCERPT": 1, "label": "OMIT_FRAGMENT",
            "unit": "kWh/kWp", "sunpath": "E/W", "drawdown_pct": 5,
        }
        for blocked in (False, True):
            with self.subTest(blocked=blocked):
                _, documents = _documents({
                    "status": "completed", "scene_summary": {"zones": [{"arrays": [detail]}]},
                    "design_facts": {"questions": [{"options": [detail]}]},
                    "financing_summary": {"terms": [detail]},
                    "verification_gate": {"suppress_headline_economics": blocked},
                })
                encoded = json.dumps(documents).casefold()
                for private in ("customer", "private fragment", "pasted excerpt", "raw_source", "sourcetext", "omit_"):
                    self.assertNotIn(private, encoded)
                physical = documents["engineering/physical.json"]["physical_inventory"]
                public = physical["scene_summary"]["zones"][0]["arrays"][0]
                self.assertEqual((public["unit"], public["sunpath"], public["drawdown_pct"]), ("kWh/kWp", "E/W", 5))
        self.assertEqual(detail["customerId"], 41)

    def test_full_projection_uses_layout_and_calendar_aliases(self):
        result = {
            "status": "completed",
            "cad_coverage": {"source": "top-level", "covered_pct": 92},
            "auto_layout_summary": {
                "gable_ridge": {"axis": "y", "ridge_m": 16.0},
                "zone_breakdown": {"EastSlope": {"modules": 10}},
            },
            "financials": {
                "calendar_summary": {
                    "load_profile_summary": {"annual_load_kwh": 12000},
                    "demand_charge_summary": {"year1_demand_savings": 5400},
                }
            },
        }

        _, docs = _documents(result)
        summary = docs["engineering/summary.json"]["engineering_summary"]
        physical = docs["engineering/physical.json"]["physical_inventory"]

        self.assertEqual(summary["cad_coverage"]["covered_pct"], 92)
        self.assertEqual(summary["gable_ridge"]["axis"], "y")
        self.assertEqual(summary["zone_breakdown"]["EastSlope"]["modules"], 10)
        self.assertEqual(summary["load_profile_summary"]["annual_load_kwh"], 12000)
        self.assertEqual(summary["demand_charge_summary"]["year1_demand_savings"], 5400)
        self.assertEqual(physical["cad_coverage"]["source"], "top-level")
        self.assertEqual(physical["gable_ridge"]["ridge_m"], 16.0)
        self.assertNotIn("zone_breakdown", physical)

    def test_audit_projection_redacts_locations_and_sensitive_keys(self):
        result = {
            "status": "completed",
            "auto_layout_summary": {
                "cad_coverage": {
                    "roof_reference": "C:/private/roof.dxf",
                    "rawPayload": "do not deliver",
                    "secret_token": "do not deliver",
                    "safe_count": 2,
                },
                "gable_ridge": {
                    "load_reference": "/home/user/load.csv",
                    "source_path": "C:/private/roof.dxf",
                    "token": "do not deliver",
                    "raw": "do not deliver",
                    "safe_axis": "y",
                },
            },
            "calendar_summary": {
                "load_profile_summary": {
                    "csv_reference": "/home/user/load.csv",
                    "api_token": "do not deliver",
                    "annual_load_kwh": 100,
                },
                "demand_charge_summary": {
                    "secret_value": "do not deliver",
                    "demand_savings": 25,
                },
            },
        }

        _, docs = _documents(result)
        encoded = json.dumps(docs, sort_keys=True)
        self.assertNotIn("C:/private/roof.dxf", encoded)
        self.assertNotIn("/home/user/load.csv", encoded)
        for key in ("rawPayload", "secret_token", "source_path", "token", "raw", "api_token", "secret_value"):
            self.assertNotIn(key, encoded)
        summary = docs["engineering/summary.json"]["engineering_summary"]
        self.assertEqual(summary["cad_coverage"]["safe_count"], 2)
        self.assertEqual(summary["gable_ridge"]["safe_axis"], "y")
        self.assertEqual(summary["load_profile_summary"]["annual_load_kwh"], 100)
        self.assertEqual(summary["demand_charge_summary"]["demand_savings"], 25)
        self.assertEqual(
            safe_evidence({"path_value": "C:/private/roof.dxf", "keep": 1}),
            {"keep": 1},
        )

    def test_legacy_result_omits_optional_ledgers(self):
        _, docs = _documents({"status": "completed"})
        summary = docs["engineering/summary.json"]["engineering_summary"]
        self.assertFalse(
            {"cad_coverage", "gable_ridge", "zone_breakdown",
             "load_profile_summary", "demand_charge_summary"} & summary.keys()
        )
        self.assertNotIn("engineering/physical.json", docs)


if __name__ == "__main__":
    unittest.main()
