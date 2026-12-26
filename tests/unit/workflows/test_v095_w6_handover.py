"""Trace source evidence and meter conclusions through the engineering archive members."""
from __future__ import annotations

import json
from pathlib import Path
import unittest

from pvsyst_auto.workflows._handover_documents import _scenario_matches, comparison_documents, engineering_documents
from pvsyst_auto.workflows._handover_inputs import Inventory
from pvsyst_auto.workflows._input_resolution import summarize_sources
from pvsyst_auto.workflows._project_intake import decision_brief
from pvsyst_auto.workflows._report_meter import _report_rows, build_meter_report_bundle, render_meter_report_html
from pvsyst_auto.workflows.design_facts import resolve_design_facts


IDENTITY = {"project": "Plant.PRJ", "variant": "VC0", "design_digest": "a" * 64}


def _documents(result):
    members = engineering_documents(Inventory(None), IDENTITY, result, {}, [], {})
    return {name: json.loads(data) for name, data in members.items()}


def _ledger(result):
    return _documents(result)["engineering/assumptions.json"]["assumptions_and_gaps"]["design_facts"]


class HandoverFactTests(unittest.TestCase):
    def test_production_decisions_conflicts_and_derivations_are_resolvable(self):
        spec, report = resolve_design_facts(Path.cwd(), {"design_sources": {
            "inspect_only": True, "select_sources": {"tilt": "brief"}, "sources": [
                {"id": "brief", "kind": "design", "text": "DC capacity: 1.2 MWp\nTilt: 18 deg\nModule count: 2000\nModules per string: 20"},
                {"id": "revision", "kind": "design", "text": "Tilt: 20 deg"},
            ],
        }})
        decision_brief(spec, report)
        self.assertFalse(report["issues"])
        compact = summarize_sources(report)
        for result in ({"design_facts": report}, {"design_evidence": {"source_report": report}, "design_facts": compact}):
            with self.subTest(bound="design_evidence" in result):
                ledger = _ledger(result)
                index = ledger["fact_index"]
                self.assertNotIn("fact_index_incomplete", ledger)
                capacity = index[ledger["decisions"]["target_dc_kw"]["fact"]]
                self.assertEqual((capacity["value"], capacity["unit"], capacity["source_id"], capacity["line"]),
                                 (1200, "kWp", "brief", 1))
                tilt = ledger["conflicts"][0]
                self.assertEqual(index[tilt["selected"]]["value"], 18)
                self.assertEqual({index[ref]["value"] for ref in tilt["facts"]}, {18, 20})
                derived = index[ledger["decisions"]["string_count"]["fact"]]
                self.assertEqual({index[ref]["value"] for ref in derived["depends_on"]}, {20, 2000})
                self.assertNotIn("1.2 MWp", json.dumps(ledger))
        self.assertTrue(_ledger({"design_facts": compact})["fact_index_incomplete"])

class ScenarioBindingTests(unittest.TestCase):
    def setUp(self):
        self.inventory = Inventory(None)
        self.inventory.note("csv", True, "included", relative="Results/Plant.csv")
        self.row = {"project": "plant.prj", "variant": "vc0", "csv_name": "PLANT.CSV", "design_digest": "A" * 64}
        self.comparison = {"operation": "engineering_scenario_comparison", "scenarios": [self.row]}

    def test_matching_csv_and_optional_digest_bind_the_delivered_child(self):
        parent = {**IDENTITY, "design_digest": "b" * 64, "shards": [IDENTITY]}
        self.inventory.coverage[0]["project"] = IDENTITY["project"]
        for row in (self.row, {key: value for key, value in self.row.items() if key != "design_digest"}):
            docs = comparison_documents(self.inventory, parent, {**self.comparison, "scenarios": [row]})
            projected = json.loads(docs["engineering/comparison.json"])["comparison"]
            self.assertEqual(projected["binding"], "scenario_project_variant_csv")

    def test_contradictory_claim_cannot_hide_behind_another_match(self):
        for change in ({"csv_name": None}, {"csv_name": "other.csv"}, {"design_digest": "b" * 64},
                       {"design_digest": "bad"}, {"design_identity": {"design_digest": "c" * 64}}):
            with self.subTest(change=change):
                invalid = {**self.row, **change}
                self.assertFalse(_scenario_matches(invalid, IDENTITY, "Plant.csv"))
                with self.assertRaises(ValueError):
                    comparison_documents(self.inventory, IDENTITY, {**self.comparison, "scenarios": [self.row, invalid]})
        with self.assertRaises(ValueError):
            comparison_documents(self.inventory, IDENTITY, {**self.comparison, "design_digest": "a" * 64,
                                  "design_identity": {"design_digest": "b" * 64}})

    def test_csv_binding_needs_both_the_row_name_and_an_actual_file(self):
        self.assertFalse(_scenario_matches(IDENTITY, IDENTITY, "Plant.csv"))
        self.assertFalse(_scenario_matches(self.row, {**IDENTITY, "design_digest": None}, "Plant.csv"))
        self.inventory.coverage[0]["state"] = "missing"
        with self.assertRaises(ValueError):
            comparison_documents(self.inventory, IDENTITY, self.comparison)


def _assessment():
    return {"status": "ok", "boundary": "grid_ac", "paired_intervals": 8760, "expected_intervals": 8760,
            "physical_coverage": {"status": "declared_match", "kind": "project", "id": "plant"},
            "simulation": {"annual_complete": True, "column": "E_Grid"}, "metrics": {"signed_bias_pct": 2.5, "nrmse_pct": 4},
            "field_validation_eligible": True, "field_validation": {"status": "assessed", "reasons": [],
            "valid_coverage_pct": 100.0, "annual_signed_bias_pct": 2.5, "monthly": [
                {"month": f"2025-{month:02d}", "paired_intervals": days * 24, "expected_intervals": days * 24,
                 "signed_bias_pct": 2.5, "nrmse_pct": 4} for month, days in enumerate((31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31), 1)
            ]}}


class MeterConclusionTests(unittest.TestCase):
    def assert_parity(self, raw, expected):
        settlement = {"cycles": 1, "annual_savings": 18}
        bundle = build_meter_report_bundle(meter_comparison=raw, meter_settlement=settlement)
        self.assertEqual(bundle.overall_status, expected)
        self.assertEqual(bundle.comparison.status, expected)
        if bundle.comparison.field_validation is not None:
            self.assertEqual(bundle.comparison.field_validation["status"], expected)
        for result in ({"meter_comparison": raw, "meter_settlement": settlement}, {"meter_validation": bundle.to_dict()}):
            docs = _documents(result)
            self.assertEqual(docs["engineering/meter_validation.json"]["meter_validation"], bundle.to_dict())
            self.assertEqual(docs["engineering/summary.json"]["engineering_summary"]["meter_validation"], bundle.to_dict())
        return bundle
