import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pvsyst_auto.workflows._input_resolution import bind_source_evidence, resolve_project_inputs
from tests.unit.core.test_components import OND


_STORED = OND.replace("PNomConv=50", "PNomConv=100").replace("PMaxOUT=50", "PMaxOUT=110").replace("Model=50kW", "Model=AC-100")


def claim(source_id, nominal):
    return {"id": source_id, "kind": "datasheet", "text": f"Inverter model: AC-100\nInverter manufacturer: Lab\n"
            f"Rated AC power: {nominal} kW\nMaximum AC power: 110 kW"}


class EquipmentFilterTests(unittest.TestCase):
    def resolve(self, *sources, **options):
        config = {"sources": list(sources), "match_components": True, "inspect_only": True, **options}
        spec = {"inverter": {"file_name": "Plant.OND"}, "design_sources": config}
        with patch("pvsyst_auto.workflows._project_intake.read_attachment", return_value=(Path("Plant.OND"), _STORED.encode())):
            return resolve_project_inputs(SimpleNamespace(workspace=Path.cwd()), spec)

    def test_lone_wrong_rating_filters_out_the_candidate_without_inventing_a_conflict(self):
        _, report = self.resolve(claim("wrong", 110))
        match = report["equipment_matches"]["inverter"]
        self.assertEqual(match["candidate_count"], 0)
        self.assertIsNone(match["selected"])
        self.assertEqual(match["rejected_by_rating"], {"nominal_ac_kw": 1})
        self.assertEqual(match["rating_filters"], {"nominal_ac_kw": 110, "max_ac_kw": 110})
        self.assertEqual(report["conflicts"], [])
        self.assertIn("filter candidates", report["issues"][0]["message"])
        self.assertIn("PNomConv", report["issues"][0]["message"])
        self.assertEqual(len([fact for fact in report["facts"] if fact["field"] == "inverter.nominal_ac_kw"]), 1)

    def test_explicit_selection_is_still_checked_against_nominal_not_maximum(self):
        claims = claim("rated", 100), claim("wrong", 110)
        _, blocked = self.resolve(*claims)
        self.assertEqual([item["field"] for item in blocked["issues"]], ["inverter.nominal_ac_kw"])
        self.assertNotIn("equipment_matches", blocked)
        _, rejected = self.resolve(*claims, inverter_rating_source="wrong")
        self.assertIsNone(rejected["equipment_matches"]["inverter"]["selected"])
        self.assertTrue(rejected["issues"])
        _, explicit = self.resolve(*claims, match_components=False, select_sources={"inverter.nominal_ac_kw": "wrong"})
        self.assertEqual(explicit["equipment_matches"]["inverter"]["candidate_count"], 0)
        self.assertTrue(explicit["issues"])
        spec, accepted = self.resolve(*claims, inverter_rating_source="rated")
        self.assertFalse(accepted["issues"], accepted["issues"])
        match = accepted["equipment_matches"]["inverter"]["selected"]
        self.assertEqual(match["ratings"]["nominal_ac_kw"], 100)
        self.assertEqual(match["ratings"]["max_ac_kw"], 110)
        self.assertEqual(accepted["conflicts"][0]["selected"], accepted["resolved"]["inverter.nominal_ac_kw"])
        fields = {"PNomConv": {"status": "declared", "value": 100}, "PMaxOUT": {"status": "declared", "value": 110}}
        components = {"OND": {"name": "Plant.OND", "sha256": match["sha256"], "electrical": {"fields": fields}},
                      "PAN": {"electrical": {"fields": {}}}}
        bind_source_evidence(accepted, spec, components)
        for key in fields:
            with self.subTest(key=key), patch.dict(fields[key], value=90), self.assertRaisesRegex(ValueError, key):
                bind_source_evidence(accepted, spec, components)
