"""Trace source evidence and scenario bindings through engineering archive members."""
from __future__ import annotations

import json
from pathlib import Path
import unittest

from pvsyst_auto.workflows._handover_documents import comparison_documents, engineering_documents
from pvsyst_auto.workflows._handover_inputs import Inventory
from pvsyst_auto.workflows._input_resolution import summarize_sources
from pvsyst_auto.workflows._project_intake import decision_brief
from pvsyst_auto.workflows.design_facts import resolve_design_facts


IDENTITY = {"project": "Plant.PRJ", "variant": "VC0", "design_digest": "a" * 64}


def _ledger(result):
    members = engineering_documents(Inventory(None), IDENTITY, result, {}, [], {})
    return json.loads(members["engineering/assumptions.json"])["assumptions_and_gaps"]["design_facts"]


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
                with self.assertRaises(ValueError):
                    comparison_documents(self.inventory, IDENTITY, {**self.comparison, "scenarios": [self.row, invalid]})
        with self.assertRaises(ValueError):
            comparison_documents(self.inventory, IDENTITY, {**self.comparison, "design_digest": "a" * 64,
                                  "design_identity": {"design_digest": "b" * 64}})

    def test_claimed_digest_and_csv_require_delivered_evidence(self):
        with self.assertRaises(ValueError):
            comparison_documents(self.inventory, {**IDENTITY, "design_digest": None}, self.comparison)
        self.inventory.coverage[0]["state"] = "missing"
        with self.assertRaises(ValueError):
            comparison_documents(self.inventory, IDENTITY, self.comparison)
